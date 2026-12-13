from __future__ import annotations

import asyncio
import importlib
import logging
import os
import time
from pathlib import Path
from typing import Any

from orchestrator.bootstrap_logging import AnimMute
from orchestrator.lifecycle_timing import emit, timed

main_logger = logging.getLogger("BridgeU.Orchestrator")
bridge_logger = logging.getLogger("BridgeU.Bridge")

def _hub_managed_startup_enabled() -> bool:
    """True when this HASHI serves a Hub-managed deployment.

    Hub sets `HASHI_HUB_MANAGED=1` for its guests. Every other deployment --
    local desktop, private install -- keeps the original blocking startup.
    """
    return (os.environ.get("HASHI_HUB_MANAGED") or "").strip() == "1"


def _primary_agent_name(agent_names) -> "str | None":
    """The Agent whose readiness lets the Workbench open."""
    names = [str(name) for name in agent_names]
    if not names:
        return None
    if "assistant" in names:
        return "assistant"
    return names[0]


def _deferred_agent_names(agent_names) -> frozenset:
    """Agents that become ready in the background (empty outside Hub management)."""
    if not _hub_managed_startup_enabled():
        return frozenset()
    primary = _primary_agent_name(agent_names)
    if primary is None:
        return frozenset()
    return frozenset(str(name) for name in agent_names if str(name) != primary)


def _note_deferred_agent(task: "asyncio.Task") -> None:
    """Keep a background Agent failure visible instead of losing it with the task."""
    try:
        error = task.exception()
    except asyncio.CancelledError:
        return
    except Exception as exc:  # pragma: no cover - defensive
        bridge_logger.warning("Deferred Agent startup unavailable: %s", type(exc).__name__)
        return
    if error is not None:
        bridge_logger.warning(
            "Deferred Agent startup failed: %s: %s", type(error).__name__, error
        )


def _gating_counts(boot_state: dict, gating_names) -> "tuple[int, int]":
    """Count ready and failed gating Agents from the live ``boot_state``.

    ``boot_state`` is mutated in place while Agents settle.  Counting a copy
    taken before startup began reported 0/N ready with the Agent already
    online, so the progress bar never advanced past its first frame.
    """
    ready = sum(
        boot_state.get(name) in {"online", "local"} for name in gating_names
    )
    failed = sum(boot_state.get(name) == "failed" for name in gating_names)
    return ready, failed


def _gating_boot_states(boot_state: dict) -> dict:
    """The states that decide the boot gate.

    Deferred Hub-managed Agents are excluded, so the terminal display and the
    service release share one boundary: whichever Agent gates the release also
    gates the progress the person is watching.
    """
    deferred = _deferred_agent_names(list(boot_state))
    return {name: state for name, state in boot_state.items() if name not in deferred}


RELEASED_STATUS_KEYS = (
    "ready",
    "services_ready",
    "phase",
    "percent",
    "agent_percent",
    "degraded",
)


def _keep_released_status(snapshot: dict, live: dict) -> dict:
    """A late background Agent must not un-publish a boot that already released.

    Once the runtime published ``services_ready`` the progress heartbeat keeps
    only the Agent bookkeeping current; service readiness, phase and percent
    stay at the released values instead of snapping back to the boot snapshot.
    """
    if not (live or {}).get("services_ready"):
        return snapshot
    merged = dict(snapshot)
    for key in RELEASED_STATUS_KEYS:
        if key in live:
            merged[key] = live[key]
    merged["services_ready"] = True
    return merged


# Worker startup is dominated by isolated imports and backend I/O.  A limit of
# two serialized six configured Agents into three avoidable waves.  Eight is a
# bounded default for larger installations while allowing common 4-8 Agent
# instances to prepare in one wave.
INITIAL_AGENT_STARTUP_CONCURRENCY = 8
STARTUP_PROGRESS_HEARTBEAT_SECONDS = 5.0
# A failed gating Agent must not end the boot while a deferred Agent is still
# starting; the wait is bounded so a hung start cannot hold startup open.
DEFERRED_AGENT_RECOVERY_WAIT_SECONDS = 120.0
STARTUP_STALL_NOTICE_SECONDS = 15.0
REMOTE_STATUS_RECONCILE_INTERVAL_SECONDS = 2.0


def _remote_issue_from_result(result: dict[str, Any], instance_id: str) -> dict[str, Any]:
    settings = result.get("settings")
    supervisor = result.get("supervisor")
    action = str(result.get("action") or "lifecycle_failed")
    service_name = str(
        result.get("service_name")
        or getattr(supervisor, "service_name", "")
        or "the configured Remote supervisor"
    )
    port = getattr(settings, "port", None)
    reason = str(result.get("reason") or "Remote did not become healthy")
    code = action if action.startswith("remote_") else f"remote_{action}"

    if action == "supervisor_unavailable":
        cause = (
            f"Hashi Remote is included with HASHI, but its OS supervisor "
            f"{service_name} is not registered or enabled"
        )
        if port is not None:
            cause += f", and no healthy HASHI Remote endpoint was found on port {port}"
        actions = [
            "Use /remote on to activate Hashi Remote.",
            "If automatic activation remains unavailable, register and enable the OS supervisor with bin/hashi-remote-ctl.sh enable (Linux/WSL) or .\\bin\\hashi_remote_ctl.ps1 enable (Windows).",
        ]
    else:
        cause = reason
        actions = [
            "Run bin/hashi-remote-ctl.sh status and inspect the Remote supervisor logs.",
            "Check remote/config.yaml and the configured instance-specific service before retrying.",
        ]

    return {
        "code": code,
        "component": "remote",
        "severity": "warning",
        "summary": f"{instance_id} Remote/HChat is unavailable; local startup will continue.",
        "cause": cause + ".",
        "impact": f"Remote/HChat cannot connect to {instance_id}.",
        "unaffected": ["local agents", "Telegram", "Workbench", "API"],
        "automatic_retry": False,
        "actions": actions,
        "details": {
            "lifecycle_action": action,
            "service_name": service_name,
            "port": port,
        },
    }


def _format_remote_issue(issue: dict[str, Any]) -> str:
    unaffected = ", ".join(str(item) for item in issue.get("unaffected") or ())
    actions = "\n".join(
        f"  {index}. {action}"
        for index, action in enumerate(issue.get("actions") or (), start=1)
    )
    retry = (
        "HASHI will retry automatically."
        if issue.get("automatic_retry")
        else "HASHI attempted the default Remote lifecycle and kept local services running."
    )
    return (
        f"{issue['summary']}\n"
        f"Cause: {issue['cause']}\n"
        f"Impact: {issue['impact']} Unaffected: {unaffected}.\n"
        f"System response: {retry}\n"
        f"Action:\n{actions}\n"
        f"Diagnostic code: {issue['code']}"
    )


class StartupManager:
    """Initial agent selection, backend preflight, and startup banner orchestration."""

    def __init__(self, kernel, console_handler):
        self.kernel = kernel
        self.console_handler = console_handler
        self._startup_header_shown = False
        self._startup_animation_completed = False
        self._remote_lifecycle_task: asyncio.Task[Any] | None = None

    def _presentation_identity(self, global_cfg=None) -> tuple[str, object]:
        paths = getattr(self.kernel, "paths", None)
        config = global_cfg or getattr(self.kernel, "global_cfg", None) or getattr(
            self.kernel,
            "global_config",
            None,
        )
        instance_name = (
            getattr(config, "instance_id", None)
            or getattr(paths, "instance_id", None)
            or "HASHI"
        )
        instance_path = (
            getattr(paths, "bridge_home", None)
            or getattr(config, "bridge_home", None)
            or getattr(config, "project_root", None)
            or "-"
        )
        return str(instance_name), instance_path

    def _show_startup_header(
        self,
        global_cfg=None,
        *,
        include_branding: bool = True,
        styled: bool = False,
    ) -> None:
        if self._startup_header_shown:
            return
        from orchestrator.banner import show_startup_header

        instance_name, instance_path = self._presentation_identity(global_cfg)
        show_startup_header(
            instance_name=instance_name,
            instance_path=instance_path,
            audit_root=instance_path if instance_path != "-" else None,
            include_branding=include_branding,
            styled=styled,
        )
        self._startup_header_shown = True

    @timed("startup.initial_agents")
    async def start_initial_agents(self, global_cfg, agent_configs, secrets) -> tuple[bool, dict]:
        selected_configs = [
            cfg for cfg in agent_configs
            if (self.kernel.selected_agents is not None and cfg.name in self.kernel.selected_agents)
            or (self.kernel.selected_agents is None and cfg.is_active)
        ]

        inactive_agent_names = [
            cfg.name for cfg in agent_configs
            if cfg.name not in [selected.name for selected in selected_configs]
        ]
        # Agents load() had to isolate: they are already absent from
        # ``agent_configs``, so report them explicitly instead of letting their
        # absence read as a clean start.
        isolated_agents = [
            (str(name), str(reason))
            for name, reason in (getattr(self.kernel, "isolated_agents", ()) or ())
        ]

        if not selected_configs and getattr(self.kernel, "_allow_empty_start", False):
            return True, {}

        if not selected_configs:
            print("\n" + "!" * 64)
            print("  CRITICAL ERROR: No active agents found.")
            print("  Please ensure at least one agent is set to 'is_active: true'")
            print("  in your 'agents.json' file.")
            print("!" * 64 + "\n")
            if isolated_agents:
                main_logger.critical(
                    "Aborting launch: every configured agent is isolated: %s",
                    "; ".join(f"{name} ({reason})" for name, reason in isolated_agents),
                )
            else:
                main_logger.critical("Aborting launch: No active agents configured.")
            return False, {}

        engine_status = self.kernel._check_backend_availability(global_cfg, selected_configs, secrets)
        startable_configs, skipped = self.kernel._partition_agents_by_availability(selected_configs, engine_status)
        # Only Agents that passed the configuration and backend checks get a
        # Worker task.  Isolated rows are reported alongside, never merged
        # in: their diagnostic labels are not Agent identities, and a label
        # that happens to equal a real Agent name would suppress it.
        initial_agent_names = [cfg.name for cfg in startable_configs]
        bridge_logger.info("Agents to start: %s", initial_agent_names)
        for label, reason in isolated_agents:
            bridge_logger.warning("Configured row '%s' isolated: %s", label, reason)
        if skipped:
            for name, reason in skipped:
                bridge_logger.warning("Skipping agent '%s': %s", name, reason)

        try:
            _, wa_cfg = self.kernel._load_whatsapp_cfg()
        except Exception:
            wa_cfg = {}

        tolerate_empty = getattr(self.kernel, "_tolerate_start_without_workers", False)
        if not initial_agent_names and not tolerate_empty:
            self._show_startup_header(global_cfg)
            print("\n" + "=" * 64)
            print("  CRITICAL ERROR: No agents can start.")
            print("  Reason: All backend engines (Gemini, Claude, etc.) are unavailable.")
            print("  Please check your 'secrets.json' for API keys and ensure")
            print("  CLI tools are installed as per the README.")
            print("=" * 64 + "\n")
            main_logger.critical("No agents can start - all backends are unavailable.")
            return False, wa_cfg

        await self._run_startup_banner(
            initial_agent_names,
            global_cfg,
            wa_cfg,
            skipped,
            inactive_agent_names,
            isolated_agents,
        )

        if not self.kernel.runtimes:
            # The gating Agent failed: wait for the first healthy Worker, or for
            # every candidate to fail, before deciding to exit.
            if await self._await_first_healthy_deferred():
                # A deferred Agent carries the boot when the gating Agent failed.
                main_logger.warning(
                    "The gating Agent did not start; a deferred Agent keeps "
                    "this boot alive."
                )
                return True, wa_cfg
            if tolerate_empty:
                main_logger.warning(
                    "No Function Worker started. Continuing in a degraded "
                    "state to keep shared Functions available for recovery."
                )
                return True, wa_cfg
            print("\n" + "*" * 64)
            print("  CRITICAL ERROR: All Function Workers failed to start.")
            print("  Please check that:")
            print("  1. The selected backend engines are available.")
            print("  2. The qualified Functions generation is usable.")
            print("  3. Worker startup errors in the instance log are resolved.")
            print("*" * 64 + "\n")
            main_logger.critical("All agents failed to start. Exiting.")
            return False, wa_cfg

        return True, wa_cfg

    def _remote_lifecycle_root(self, global_config=None):
        if global_config is None:
            global_config = getattr(self.kernel, "global_cfg", None) or getattr(
                self.kernel,
                "global_config",
                None,
            )
        portable_root = str(os.environ.get("HASHI_REMOTE_ROOT") or "").strip()
        return (
            portable_root
            or getattr(global_config, "bridge_home", None)
            or getattr(global_config, "project_root", None)
        )

    @staticmethod
    def _remote_status_from_result(result: dict[str, Any]) -> dict[str, Any]:
        action = str(result.get("action") or "unknown")
        settings = result.get("settings")
        return {
            "available": bool(result.get("ok")),
            "enabled": bool(getattr(settings, "enabled", action != "skipped")),
            "supervised": bool(
                getattr(settings, "supervised", False)
                and action not in {"started_child", "started_child_fallback"}
                and not isinstance(result.get("supervisor_fallback"), dict)
            ),
            "supervisor_requested": bool(getattr(settings, "supervised", False)),
            "action": action,
            "port": result.get("port") or getattr(settings, "port", None),
            "service_name": str(result.get("service_name") or ""),
            "remote_state": result.get("remote_state"),
            "discovery_state": result.get("discovery_state"),
            "trust_state": result.get("trust_state"),
        }

    async def _ensure_remote_lifecycle(self, global_config=None) -> None:
        if getattr(self.kernel, "_shared_replacement_candidate", False):
            # An uncommitted candidate cannot touch the old owner's Remote.
            # The independent Remote supervisor keeps the healthy sidecar;
            # shared replacement commit does not restart or inspect it.
            return
        if global_config is None:
            global_config = getattr(self.kernel, "global_cfg", None) or getattr(
                self.kernel,
                "global_config",
                None,
            )
        root = self._remote_lifecycle_root(global_config)
        instance_id = str(
            getattr(global_config, "instance_id", None)
            or getattr(getattr(self.kernel, "paths", None), "instance_id", None)
            or "HASHI"
        ).upper()
        try:
            remote_lifecycle = importlib.import_module(
                "orchestrator.remote_lifecycle"
            )
            code_root = getattr(global_config, "project_root", None)
            source_options = (
                {"code_root": code_root}
                if root and code_root and Path(root).resolve() != Path(code_root).resolve() else {}
            )
            result = await remote_lifecycle.ensure_remote_started(root, **source_options)
        except Exception as exc:
            result = {
                "ok": False,
                "action": "lifecycle_check_failed",
                "reason": f"{type(exc).__name__}: {exc}",
                "settings": None,
            }
        action = result.get("action")
        remote_status = self._remote_status_from_result(result)
        setattr(self.kernel, "remote_lifecycle_status", remote_status)
        status = dict(getattr(self.kernel, "startup_status", {}) or {})
        status["remote"] = remote_status
        self.kernel.startup_status = status
        if result.get("ok"):
            bridge_logger.info(
                "Hashi Remote lifecycle: %s on port %s",
                action,
                remote_status["port"],
            )
            supervisor_fallback = result.get("supervisor_fallback")
            if isinstance(supervisor_fallback, dict):
                bridge_logger.warning(
                    "Hashi Remote is active for %s through the bundled child lifecycle, "
                    "but the OS supervisor could not be activated (%s). "
                    "Use /remote on|off to control Remote. For availability independent "
                    "of HASHI Core, register and enable the platform Remote supervisor.",
                    instance_id,
                    supervisor_fallback.get("reason") or "no detail",
                )
            supervisor_refresh = result.get("supervisor_refresh")
            if isinstance(supervisor_refresh, dict) and not supervisor_refresh.get("ok"):
                bridge_logger.warning(
                    "Hashi Remote is active for %s, but its OS supervisor registration "
                    "could not be refreshed (%s). Use /remote on to retry activation; "
                    "if needed, register and enable the platform Remote supervisor.",
                    instance_id,
                    supervisor_refresh.get("reason") or "no detail",
                )
            process = result.get("process")
            if process is not None:
                setattr(self.kernel, "_remote_lifecycle_process", process)
            return
        if action == "skipped":
            bridge_logger.info(
                "Hashi Remote lifecycle: %s (%s)",
                action,
                result.get("reason") or "disabled by configuration",
            )
            return

        issue = _remote_issue_from_result(result, instance_id)
        issues = list(status.get("issues") or ())
        if not any(item.get("code") == issue["code"] for item in issues):
            issues.append(issue)
        status["issues"] = issues
        status["degraded"] = True
        self.kernel.startup_status = status
        message = _format_remote_issue(issue)
        bridge_logger.warning(message)

    def schedule_remote_lifecycle(self, global_config=None) -> asyncio.Task[Any] | None:
        """Start or inspect Remote after local services are already usable.

        A shared hot-replacement candidate deliberately does nothing: the
        healthy sidecar remains owned by its independent supervisor.  The task
        is single-owner and non-overlapping for cold/initial startup.
        """

        if getattr(self.kernel, "_shared_replacement_candidate", False):
            return None
        current = self._remote_lifecycle_task
        if current is not None and not current.done():
            return current
        task = asyncio.create_task(
            self._ensure_remote_lifecycle(global_config),
            name="remote-lifecycle-activation",
        )
        self._remote_lifecycle_task = task

        def clear(completed: asyncio.Task[Any]) -> None:
            if self._remote_lifecycle_task is completed:
                self._remote_lifecycle_task = None

        task.add_done_callback(clear)
        return task

    async def reconcile_remote_status(self, *, publish: bool = True) -> None:
        """Clear a latched startup Remote issue after live Remote recovery."""

        status = dict(getattr(self.kernel, "startup_status", {}) or {})
        previous_issues = list(status.get("issues") or ())

        def _is_remote_lifecycle_issue(issue) -> bool:
            return (
                isinstance(issue, dict)
                and issue.get("component") == "remote"
                and str(issue.get("code") or "").startswith("remote_")
            )

        if not any(_is_remote_lifecycle_issue(issue) for issue in previous_issues):
            return

        now = time.monotonic()
        last_check = float(getattr(self, "_remote_status_checked_at", 0.0) or 0.0)
        if now - last_check < REMOTE_STATUS_RECONCILE_INTERVAL_SECONDS:
            return
        self._remote_status_checked_at = now

        try:
            remote_lifecycle = importlib.import_module("orchestrator.remote_lifecycle")
            inspect_remote = getattr(remote_lifecycle, "inspect_remote")
            result = await inspect_remote(self._remote_lifecycle_root())
        except Exception as exc:
            bridge_logger.debug(
                "Remote health reconciliation deferred: %s: %s",
                type(exc).__name__,
                exc,
            )
            return

        remote_status = self._remote_status_from_result(result)
        setattr(self.kernel, "remote_lifecycle_status", remote_status)
        status["remote"] = remote_status
        resolved = bool(result.get("ok")) or result.get("action") == "skipped"
        if not resolved:
            self.kernel.startup_status = status
            return

        issues = [
            issue for issue in previous_issues
            if not _is_remote_lifecycle_issue(issue)
        ]
        degraded = bool(
            status.get("failed_agents")
            or any(
                isinstance(issue, dict)
                and issue.get("severity") in {"warning", "error", "critical"}
                for issue in issues
            )
        )
        status.update(issues=issues, degraded=degraded)
        if status.get("services_ready"):
            status.update(
                ready=not degraded,
                phase="degraded" if degraded else "ready",
            )
        self.kernel.startup_status = status

        if publish:
            bridge_logger.info("Hashi Remote startup degradation recovered.")
            main_logger.info(
                "Hashi Remote recovered; current health is ready.",
                extra={"terminal_safe": True},
            )
            report = getattr(self.kernel, "_report_startup", None)
            if callable(report):
                report()

    def _publish_startup_issues(self, issues: list[dict[str, Any]]) -> None:
        for issue in issues:
            if isinstance(issue, dict) and issue.get("component") == "remote":
                main_logger.warning(_format_remote_issue(issue))

    def _command_registry_notices(self) -> list[dict[str, Any]]:
        notices: dict[tuple[str, str], dict[str, Any]] = {}
        for runtime in getattr(self.kernel, "runtimes", ()):
            metadata = getattr(runtime, "metadata", {})
            if not isinstance(metadata, dict):
                continue
            for raw_notice in metadata.get("command_registry_notices") or ():
                if not isinstance(raw_notice, dict):
                    continue
                command = str(raw_notice.get("command") or "").strip()
                module = str(raw_notice.get("module") or "").strip()
                if not command or not module:
                    continue
                key = (command, module)
                current = notices.setdefault(
                    key,
                    {
                        "code": "protected_private_command_override",
                        "command": command,
                        "module": module,
                        "callbacks_ignored": False,
                    },
                )
                current["callbacks_ignored"] = bool(
                    current["callbacks_ignored"]
                    or raw_notice.get("callbacks_ignored")
                )
        return [notices[key] for key in sorted(notices)]

    def _publish_command_registry_notice(self, notices: list[dict[str, Any]]) -> None:
        if not notices:
            return
        affected = ", ".join(
            f"/{notice['command']} ({notice['module']})" for notice in notices
        )
        callbacks_ignored = any(
            notice.get("callbacks_ignored") for notice in notices
        )
        callback_result = (
            " Callbacks supplied by those protected overrides were also ignored."
            if callbacks_ignored
            else ""
        )
        message = (
            "Local command extension compatibility: ignored "
            f"{len(notices)} protected override(s): {affected}.\n"
            "Cause: those command names are protected because HASHI Core already provides them.\n"
            "Impact: the HASHI Core commands remain active; startup can continue."
            f"{callback_result}\n"
            "System response: the local command extension overrides were not loaded.\n"
            "Action: none is required unless those local command extensions still contain behavior you need; update or remove them only after checking other HASHI instances."
        )
        main_logger.info(message)
        bridge_logger.info(message)

    @timed("startup.agents_and_services")
    async def _await_first_healthy_deferred(self) -> bool:
        """Let a deferred Agent decide the boot when the gating Agent failed."""
        pending = [
            task
            for task in getattr(self.kernel, "_deferred_agent_starts", ()) or ()
            if not task.done()
        ]
        loop = asyncio.get_running_loop()
        deadline = loop.time() + DEFERRED_AGENT_RECOVERY_WAIT_SECONDS
        while pending and not getattr(self.kernel, "runtimes", None):
            remaining = deadline - loop.time()
            if remaining <= 0:
                bridge_logger.warning(
                    "Deferred Agent starts did not become ready within %.0fs.",
                    DEFERRED_AGENT_RECOVERY_WAIT_SECONDS,
                )
                return bool(getattr(self.kernel, "runtimes", None))
            # FIRST_COMPLETED: a deferred Agent that registers a Worker has
            # already decided the boot, so one hung start must not hold the
            # caller until the whole budget expires.
            await asyncio.wait(
                pending, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
            )
            pending = [task for task in pending if not task.done()]
        return bool(getattr(self.kernel, "runtimes", None))

    async def _run_startup_banner(self, initial_agent_names, global_cfg, wa_cfg, skipped, inactive_agent_names, isolated=()):
        boot_state = {name: "pending" for name in initial_agent_names}
        boot_reason = {}
        isolated = [(str(name), str(reason)) for name, reason in isolated]
        # An isolated row failed before a Worker was ever asked to start, so
        # it is reported as failed.  Its label is a diagnostic, not an
        # Agent identity: report it only when no real Agent carries the
        # same name, otherwise the label would overwrite a healthy
        # Agent's state and hide its Worker task.
        isolated_names = {
            name for name, _reason in isolated if name not in boot_state
        }
        for name, reason in isolated:
            if name in isolated_names:
                boot_state[name] = "failed"
                boot_reason[name] = reason
        previous_status = dict(getattr(self.kernel, "startup_status", {}) or {})
        startup_progress = {
            "phase": "qualifying_generation",
            "ready": False,
            "degraded": bool(previous_status.get("issues")),
            "services_ready": False,
            "generation_id": None,
            "issues": list(previous_status.get("issues") or ()),
            "notices": list(previous_status.get("notices") or ()),
            "remote": previous_status.get("remote"),
            "agent_order": list(boot_state),
            "agent_states": dict(boot_state),
            "agent_reasons": {},
            "skipped_agents": list(skipped),
        }
        started = getattr(self.kernel, "_startup_started_monotonic", time.monotonic())
        _gating_names = tuple(_gating_boot_states(boot_state) or dict(boot_state))
        total = len(_gating_names)
        last_progress_signature: tuple[Any, ...] | None = None
        last_progress_at = started
        reported_stall_signature: tuple[Any, ...] | None = None

        def _publish_progress(*, report_stall: bool = False) -> None:
            nonlocal last_progress_signature, last_progress_at, reported_stall_signature
            now = time.monotonic()
            ready_agents, failed_agents = _gating_counts(boot_state, _gating_names)
            completed = ready_agents + failed_agents
            agent_percent = round((completed / total) * 100) if total else 100
            generation_ready = bool(startup_progress.get("generation_id"))
            overall_percent = min(
                90,
                (15 if generation_ready else 5)
                + round(75 * (completed / total if total else 1.0)),
            )
            snapshot = {
                **startup_progress,
                "agent_states": dict(boot_state),
                "agent_reasons": dict(boot_reason),
                "completed": completed,
                "ready_agents": ready_agents,
                "local_agents": sum(
                    state == "local" for state in boot_state.values()
                ),
                "failed_agents": failed_agents,
                "connecting_agents": sum(
                    state == "connecting" for state in boot_state.values()
                ),
                "pending_agents": sum(
                    state == "pending" for state in boot_state.values()
                ),
                "waiting_for": sorted(
                    name
                    for name, state in boot_state.items()
                    if state in {"pending", "connecting"}
                ),
                "total": total,
                "agent_percent": agent_percent,
                "percent": overall_percent,
                "elapsed_seconds": round(now - started, 1),
            }
            startup_progress.update(snapshot)
            self.kernel.startup_status = _keep_released_status(
                dict(snapshot), dict(getattr(self.kernel, "startup_status", {}) or {})
            )
            signature = (
                snapshot["phase"],
                snapshot.get("generation_id"),
                tuple(sorted(boot_state.items())),
            )
            if signature != last_progress_signature:
                last_progress_signature = signature
                last_progress_at = now
                reported_stall_signature = None
            elif (
                report_stall
                and now - last_progress_at >= STARTUP_STALL_NOTICE_SECONDS
                and reported_stall_signature != signature
            ):
                reported_stall_signature = signature
                bridge_logger.info(
                    "Startup is still waiting: phase=%s agents=%s/%s ready; "
                    "waiting_for=%s no_state_change=%.1fs elapsed=%.1fs",
                    snapshot["phase"],
                    ready_agents,
                    total,
                    ",".join(snapshot["waiting_for"]) or "service startup",
                    now - last_progress_at,
                    snapshot["elapsed_seconds"],
                )

        async def _prepare_initial_generation():
            _publish_progress()
            prepare = getattr(self.kernel.function_workers, "prepare_generation", None)
            if not callable(prepare):
                startup_progress["phase"] = "starting_workers"
                _publish_progress()
                return None, None
            pinned = getattr(self.kernel, "_startup_artifact", None)
            if pinned is not None:
                from orchestrator.kernel_artifact import validate_artifact_identity
                generation, generation_root = pinned
                await asyncio.to_thread(
                    validate_artifact_identity,
                    generation_root,
                    generation.manifest.to_dict(),
                )
            else:
                generation, generation_root = await prepare()
            startup_progress.update(
                {
                    "phase": "starting_workers",
                    "generation_id": generation.manifest.generation_id,
                }
            )
            _publish_progress()
            return generation, generation_root

        configured_limit = getattr(global_cfg, "startup_agent_concurrency", INITIAL_AGENT_STARTUP_CONCURRENCY)
        if type(configured_limit) is not int or not 1 <= configured_limit <= 16:
            raise ValueError("startup_agent_concurrency must be an integer from 1 to 16")
        startup_limit = max(1, min(configured_limit, len(initial_agent_names) or 1))
        startup_progress["startup_concurrency"] = startup_limit
        bridge_logger.info("Agent startup concurrency: %s for %s configured Agents", startup_limit, len(initial_agent_names))
        startup_sem = asyncio.Semaphore(startup_limit)

        async def _start_initial_agent(agent_name: str):
            try:
                generation, generation_root = await asyncio.shield(
                    prepared_generation_task
                )
            except Exception as e:
                boot_state[agent_name] = "failed"
                boot_reason[agent_name] = f"{type(e).__name__}: {e}"
                _publish_progress()
                bridge_logger.error(
                    "%s: pending -> failed (generation: %s)",
                    agent_name,
                    e,
                )
                return agent_name, (False, str(e))
            queued_at = time.perf_counter()
            async with startup_sem:
                emit("startup.agent_queue_wait", duration_ms=(time.perf_counter() - queued_at) * 1000, agent=agent_name, concurrency=startup_limit)
                boot_state[agent_name] = "connecting"
                bridge_logger.info("%s: pending -> connecting", agent_name)
                _publish_progress()
                try:
                    selected_generation, selected_root = getattr(self.kernel, "_startup_agent_artifacts", {}).get(
                        agent_name, (generation, generation_root))
                    if selected_generation is None:
                        ok, msg = await self.kernel.start_agent(agent_name)
                    else:
                        ok, msg = await self.kernel.start_agent(
                            agent_name,
                            generation=selected_generation,
                            generation_root=selected_root,
                        )
                except Exception as e:
                    main_logger.exception("Unexpected startup error for '%s': %s", agent_name, e)
                    boot_state[agent_name] = "failed"
                    boot_reason[agent_name] = f"{type(e).__name__}: {e}"
                    _publish_progress()
                    bridge_logger.error("%s: connecting -> failed (exception: %s)", agent_name, e)
                    return agent_name, (False, str(e))
                if ok:
                    new_state = "local" if "LOCAL MODE" in msg.upper() else "online"
                    snapshot = getattr(self.kernel.function_workers, "telegram_ingress_snapshot", None)
                    if (getattr(self.kernel, "_handoff_draining", False)
                            and callable(snapshot) and snapshot(agent_name).get("configured")):
                        # Worker readiness precedes shared Connector activation.
                        new_state = "online"
                    boot_state[agent_name] = new_state
                    if (new_state == "local" and (not callable(snapshot)
                            or snapshot(agent_name).get("configured", True))):
                        boot_reason[agent_name] = "Telegram unavailable"
                    bridge_logger.info("%s: connecting -> %s", agent_name, new_state)
                else:
                    boot_state[agent_name] = "failed"
                    boot_reason[agent_name] = msg
                    bridge_logger.error("%s: connecting -> failed (%s)", agent_name, msg)
                _publish_progress()
                return agent_name, (ok, msg)

        async def _progress_heartbeat() -> None:
            while True:
                await asyncio.sleep(STARTUP_PROGRESS_HEARTBEAT_SECONDS)
                if all(
                    state in {"online", "local", "failed"}
                    for state in boot_state.values()
                ):
                    return
                _publish_progress(report_stall=True)

        _deferred_agents = _deferred_agent_names(initial_agent_names)
        _background_agent_starts: list[asyncio.Task] = []
        # Shutdown must be able to cancel these, so the runtime owns the list.
        self.kernel._deferred_agent_starts = _background_agent_starts

        async def _start_or_defer(agent_name: str):
            """Start the gating Agent now; the remaining Agents start in the background."""
            if agent_name in _deferred_agents:
                deferred = asyncio.create_task(
                    _start_initial_agent(agent_name),
                    name=f"boot-deferred-{agent_name}",
                )
                _background_agent_starts.append(deferred)
                deferred.add_done_callback(_note_deferred_agent)
                return agent_name, (True, "deferred to the background")
            return await _start_initial_agent(agent_name)

        startup_tasks = []
        if initial_agent_names:
            prepared_generation_task = asyncio.create_task(
                _prepare_initial_generation(),
                name="boot-function-generation",
            )
            startup_tasks = [
                asyncio.create_task(_start_or_defer(name), name=f"boot-{name}")
                for name in initial_agent_names
            ]
        progress_heartbeat = asyncio.create_task(
            _progress_heartbeat(),
            name="boot-progress-heartbeat",
        )

        from orchestrator.banner import StartupAnimationResult, show_startup_banner

        _, instance_path = self._presentation_identity(global_cfg)

        def _run_banner() -> StartupAnimationResult:
            return show_startup_banner(
                agent_names=list(boot_state),
                boot_state=boot_state,
                workbench_port=global_cfg.workbench_port,
                wa_enabled=bool(wa_cfg.get("enabled")),
                api_gateway_enabled=self.kernel.enable_api_gateway,
                skipped_agents=skipped,
                logo_only=True,
                inactive_agents=inactive_agent_names,
                boot_reason=boot_reason,
                startup_progress=startup_progress,
                gate_agents=frozenset(_gating_names),
                audit_root=instance_path if instance_path != "-" else None,
                fallback_to_static=False,
            )

        mute = AnimMute()
        if self.console_handler is not None:
            self.console_handler.addFilter(mute)

        try:
            results = await asyncio.gather(
                asyncio.get_running_loop().run_in_executor(None, _run_banner),
                *startup_tasks,
                return_exceptions=True,
            )
        finally:
            progress_heartbeat.cancel()
            await asyncio.gather(progress_heartbeat, return_exceptions=True)
            if self.console_handler is not None:
                self.console_handler.removeFilter(mute)

        animation_result = results[0]
        self._startup_animation_completed = bool(
            isinstance(animation_result, StartupAnimationResult)
            and animation_result.completed
        )
        if isinstance(animation_result, BaseException):
            from orchestrator.terminal_console import record_output_exception

            record_output_exception(
                purpose="startup_animation",
                sink="animation_executor",
                error=animation_result,
            )
        self._show_startup_header(
            global_cfg,
            include_branding=not self._startup_animation_completed,
            styled=self._startup_animation_completed,
        )

        issues = list(startup_progress.get("issues") or ())

        def _add_issue(issue: dict[str, Any]) -> None:
            if not any(
                isinstance(existing, dict)
                and existing.get("code") == issue["code"]
                for existing in issues
            ):
                issues.append(issue)

        failed_names = sorted(
            name for name, state in boot_state.items()
            if state == "failed" and name not in isolated_names
        )
        if isolated:
            _add_issue(
                {
                    "code": "agent_config_isolated",
                    "component": "config",
                    "severity": "warning",
                    "summary": f"{len(isolated)} configured agent(s) were isolated before startup.",
                    "cause": "Their agent.md or workspace could not be read or validated.",
                    "impact": "The affected agents are unavailable; every other Agent and service still starts.",
                    "automatic_retry": False,
                    "actions": [
                        "Repair the reported agent.md or workspace path, then restart the instance or start that Agent again."
                    ],
                    "details": {
                        "agents": [name for name, _reason in isolated],
                        "reasons": {name: reason for name, reason in isolated},
                    },
                }
            )
        if failed_names:
            _add_issue(
                {
                    "code": "agent_startup_failed",
                    "component": "function_workers",
                    "severity": "warning",
                    "summary": f"{len(failed_names)} configured agent(s) failed to start.",
                    "cause": "One or more Function Workers did not complete backend or Telegram startup.",
                    "impact": "The affected agents are unavailable; other started agents remain usable.",
                    "automatic_retry": False,
                    "actions": ["Review the per-agent startup errors and correct the reported provider or Telegram configuration."],
                    "details": {
                        "agents": failed_names,
                        "reasons": {
                            name: str(boot_reason.get(name) or "unknown")
                            for name in failed_names
                        },
                    },
                }
            )
        local_names = sorted(
            name for name, state in boot_state.items()
            if state == "local" and boot_reason.get(name) == "Telegram unavailable"
        )
        if local_names:
            _add_issue(
                {
                    "code": "agent_telegram_unavailable",
                    "component": "telegram",
                    "severity": "warning",
                    "summary": f"{len(local_names)} agent(s) started in local mode without Telegram.",
                    "cause": "Telegram startup was unavailable for the affected agents.",
                    "impact": "Workbench and other local surfaces remain usable for those agents, but Telegram does not.",
                    "automatic_retry": False,
                    "actions": ["Check the affected bot tokens and Telegram network access, then start those agents again."],
                    "details": {"agents": local_names},
                }
            )
        if skipped:
            skipped_names = sorted(str(name) for name, _reason in skipped)
            _add_issue(
                {
                    "code": "agent_backend_unavailable",
                    "component": "providers",
                    "severity": "warning",
                    "summary": f"{len(skipped_names)} configured agent(s) were skipped because their backend was unavailable.",
                    "cause": "Backend preflight rejected the affected agent configurations.",
                    "impact": "The skipped agents are unavailable; other started agents remain usable.",
                    "automatic_retry": False,
                    "actions": ["Correct the provider credentials or CLI availability reported for each skipped agent, then start them again."],
                    "details": {
                        "agents": skipped_names,
                        "reasons": {
                            str(name): str(reason) for name, reason in skipped
                        },
                    },
                }
            )
        startup_progress["issues"] = issues
        startup_progress["degraded"] = bool(issues)
        _final_gating = _gating_boot_states(boot_state) or dict(boot_state)
        startup_progress["phase"] = (
            "agents_ready"
            if all(state == "online" for state in _final_gating.values()) and not skipped
            else "agents_degraded"
        )
        _publish_progress()

        command_notices = self._command_registry_notices()
        if command_notices:
            startup_progress["notices"] = command_notices
            self.kernel.startup_status = _keep_released_status(
                dict(startup_progress),
                dict(getattr(self.kernel, "startup_status", {}) or {}),
            )
        self._publish_startup_issues(list(startup_progress.get("issues") or ()))
        if command_notices:
            self._publish_command_registry_notice(command_notices)

        if skipped:
            for name, reason in skipped:
                main_logger.warning("Skipping agent '%s': %s", name, reason)

        for task in startup_tasks:
            if task.cancelled():
                continue
            try:
                _agent_name, (ok, message) = task.result()
                if not ok:
                    main_logger.error(message)
            except Exception as e:
                main_logger.error("Unexpected error reading startup task result: %s", e)

    @staticmethod
    def _runtime_is_online(handle, startup_state: str) -> bool:
        if handle is None:
            return False
        metadata = dict(getattr(handle, "metadata", {}) or {})
        client = getattr(handle, "client", None)
        process = getattr(client, "process", None)
        alive = True
        is_alive = getattr(process, "is_alive", None)
        if callable(is_alive):
            try:
                alive = bool(is_alive())
            except Exception:
                alive = False
        if bool(getattr(client, "closed", False)):
            alive = False
        if getattr(handle, "_offline_error", None):
            alive = False

        phase = str(metadata.get("worker_phase") or "").upper()
        accepting = metadata.get("worker_accepting")
        backend_ready = bool(getattr(handle, "backend_ready", True))
        if phase or accepting is not None:
            return (
                alive
                and backend_ready
                and phase == "ACTIVE"
                and bool(accepting)
            )
        return alive and startup_state in {"online", "local"}

    def reconcile_connector_status(self, errors=None, *, pending=False, publish=True) -> None:
        """Derive startup health from current ingress; retain active failures."""
        status = dict(getattr(self.kernel, "startup_status", {}) or {})
        previous_issues = list(status.get("issues") or [])
        states = dict(status.get("agent_states") or {})
        reasons = dict(status.get("agent_reasons") or {})
        workers = self.kernel.function_workers
        snapshot = getattr(workers, "telegram_ingress_snapshot", None)
        unavailable = []
        connecting = []
        runtimes = self.kernel._runtime_map()
        # Successful startup entries are projections, not a second Agent registry.
        # Keep failed/pending entries so missing Workers cannot hide startup failures.
        removed = {name for name, state in states.items()
                   if state in {"online", "local"} and name not in runtimes}
        resolved_activation_errors = set(removed)
        for name in removed:
            states.pop(name, None)
            reasons.pop(name, None)
        for name, handle in runtimes.items():
            ingress = dict(snapshot(name) or {}) if callable(snapshot) else {}
            configured = ingress.get("configured", name in getattr(workers, "_telegram_ingress", {}))
            ingress_connected = bool(
                ingress.get("running") and ingress.get("connected")
            )
            connected = bool(
                ingress_connected and getattr(handle, "telegram_connected", False)
            )
            if not configured or ingress_connected:
                resolved_activation_errors.add(name)
            if configured:
                if connected:
                    states[name] = "online"
                    reasons.pop(name, None)
                elif pending:
                    connecting.append(name)
                    states[name] = "local"
                    reasons[name] = "Telegram connecting in background"
                else:
                    unavailable.append(name)
                    states[name] = "local"
                    reasons[name] = "Telegram unavailable"
            else:
                # A tokenless Clone is deliberately usable through local APIs.
                states[name] = "local"
                reasons.pop(name, None)

        if errors is None:
            errors = dict(status.get("connector_errors") or {})
            for name in resolved_activation_errors:
                errors.pop(name, None)
        else:
            errors = dict(errors)
        issues = [issue for issue in previous_issues if issue.get("code") not in {
            "agent_telegram_unavailable", "connector_activation"}]
        if unavailable:
            ingress_owners = getattr(workers, "_telegram_ingress", {})
            retryable = any(
                (ingress := ingress_owners.get(name)) is not None
                and not getattr(ingress, "permanent_failure_reason", None)
                and not getattr(runtimes.get(name), "metadata", {}).get(
                    "telegram_connector_permanent_failure"
                )
                for name in unavailable
            )
            issues.append({
                "code": "agent_telegram_unavailable", "component": "telegram",
                "severity": "warning", "summary": f"{len(unavailable)} agent(s) have no active Telegram connection.",
                "automatic_retry": retryable,
                "details": {"agents": sorted(unavailable)},
            })
        if errors:
            issues.append({"code": "connector_activation", "component": "connectors",
                "severity": "warning", "summary": "Connectors are retrying activation",
                "details": errors, "automatic_retry": True})
        degraded = bool(status.get("failed_agents") or any(
            issue.get("severity") in {"warning", "error", "critical"} for issue in issues))
        order = [name for name in status.get("agent_order", states) if name not in removed]
        order.extend(name for name in states if name not in order)
        ready_agents = sum(state in {"online", "local"} for state in states.values())
        # Local readiness is an independent projection of installed Workers and
        # local services. Remote, Telegram, WhatsApp and other external
        # connectors may degrade independently but cannot veto it.
        local_ready = bool(status.get("services_ready")) and not status.get("failed_agents") and all(
            self._runtime_is_online(runtimes.get(name), state)
            for name, state in states.items()
        ) and not any(
            issue.get("severity") in {"warning", "error", "critical"}
            and issue.get("component") not in {
                "telegram", "remote", "whatsapp", "connectors"
            }
            for issue in issues
        )
        status.update(agent_order=order, total=len(states), ready_agents=ready_agents,
            completed=ready_agents + sum(state == "failed" for state in states.values()),
            issues=issues, connector_errors=errors, degraded=degraded,
            ready=local_ready, connectors_pending=bool(pending or connecting),
            phase="degraded" if degraded else "ready" if local_ready else "connecting",
            agent_states=states, agent_reasons=reasons,
            connecting_agents=len(connecting),
            local_agents=sum(state == "local" for state in states.values()),
            waiting_for=sorted(connecting))
        self.kernel.startup_status = status
        if pending or not publish:
            return
        signature = (tuple(sorted(states.items())), tuple(sorted(unavailable)),
                     tuple(sorted(errors)), tuple(issue.get("code") for issue in issues))
        if signature == getattr(self, "_connector_status_signature", None):
            return
        self._connector_status_signature = signature
        previous_codes = {issue.get("code") for issue in previous_issues}
        current_codes = {issue.get("code") for issue in issues}
        if not (unavailable or errors) and (previous_codes - current_codes) & {
                "agent_telegram_unavailable", "connector_activation"}:
            main_logger.info("Connector startup recovered.", extra={"terminal_safe": True})
            bridge_logger.info("Connector startup recovered.")
        if unavailable or errors:
            main_logger.warning("Connector startup is degraded; inspect /api/health for affected agents.",
                                extra={"terminal_safe": True})
        report = getattr(self.kernel, "_report_startup", None)
        if callable(report):
            reported = getattr(self, "_connector_startup_reported", False)
            reported_degraded = getattr(self, "_connector_reported_degraded", None)
            # Render the full startup summary for the first published connector
            # state and whenever degradation actually flips. Individual agent
            # transitions inside the same degradation state must not redraw the
            # banner, but a recovery (or a fresh failure) has to, otherwise the
            # last rendered summary keeps showing stale connector health.
            if not reported or reported_degraded is not degraded:
                self._connector_startup_reported = True
                self._connector_reported_degraded = degraded
                report()

    def show_startup_status(self) -> None:
        """Render verified Worker, Telegram ingress, and live service state."""

        from orchestrator.banner import (
            AgentBannerStatus,
            service_banner_statuses,
            show_startup_status,
        )

        startup = dict(getattr(self.kernel, "startup_status", {}) or {})
        states = dict(startup.get("agent_states") or {})
        agent_order = [str(name) for name in startup.get("agent_order") or ()]
        runtime_map = dict(self.kernel._runtime_map())
        for name in runtime_map:
            if name not in agent_order:
                agent_order.append(name)

        workers = getattr(self.kernel, "function_workers", None)
        ingress_snapshot = getattr(workers, "telegram_ingress_snapshot", None)
        agent_rows = []
        for name in agent_order:
            handle = runtime_map.get(name)
            startup_state = str(states.get(name) or "").casefold()
            online = self._runtime_is_online(handle, startup_state)
            telegram_connected: bool | None = None
            if handle is not None:
                telegram_connected = bool(
                    getattr(handle, "telegram_connected", False)
                )
                if callable(ingress_snapshot):
                    try:
                        ingress = dict(ingress_snapshot(name) or {})
                    except Exception:
                        ingress = {}
                    telegram_connected = bool(
                        telegram_connected
                        and ingress.get("running")
                        and ingress.get("connected")
                    )
            agent_rows.append(
                AgentBannerStatus(
                    name=name,
                    state="ONLINE" if online else "FAILED",
                    telegram_connected=telegram_connected,
                )
            )

        registry = getattr(self.kernel, "endpoint_registry", None)
        snapshot = getattr(registry, "snapshot", None)
        try:
            services = dict((snapshot() if callable(snapshot) else {}).get("services") or {})
        except Exception:
            services = {}
        service_rows = service_banner_statuses(services)

        instance_name, instance_path = self._presentation_identity()
        show_startup_status(
            agents=agent_rows,
            services=service_rows,
            instance_name=instance_name,
            audit_root=instance_path if instance_path != "-" else None,
            styled=self._startup_animation_completed,
        )
# HASHI-Fingerprint: hfp_3037e7b957c542ea92f68347974560c7
