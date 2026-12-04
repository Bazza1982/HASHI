from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from orchestrator.reboot_receipts import (
    ACTIVE,
    MAX_DELIVERY_ATTEMPTS,
    REBOOT_TIMING_STAGES,
    REBOOT_WORK_COUNTS,
    RebootReceipts,
)
from orchestrator.agent_stop_fence import AgentStopFenceStore, stop_fence_path
from orchestrator.reboot_ui import operation_notice, render_notice
from orchestrator import reboot_capture, runtime_session, ui_language
from orchestrator.telegram_delivery_failover import send_runtime_notice
from orchestrator.kernel_process import instance_runtime_dir, write_record
from orchestrator.reboot_adoption_bridge import legacy_handoff_markers

from orchestrator.function_worker_supervisor import (
    AgentRuntimeHandle,
    FunctionWorkerClient,
    FunctionWorkerError,
)
from orchestrator.function_generation import UncommittedFunctionSourceError

main_logger = logging.getLogger("BridgeU.Orchestrator")
bridge_logger = logging.getLogger("BridgeU.Bridge")
# Interactive recovery must not wait two minutes for a stuck task.
# This Functions policy does not alter generic Worker lifecycle timeouts.
REBOOT_DRAIN_TIMEOUT_SECONDS = 10.0
# Qualification (240s), drain (180s), activation (360s), and commit (120s)
# have independent bounded stages. Leave headroom before declaring a missing
# Core receipt unconfirmed; this timeout never changes Core's own transaction.
# Progress is durable before cutover. Optional chat delivery gets a bounded
# head start, never a permission gate or a browser-render dependency.
REBOOT_START_NOTICE_TIMEOUT_SECONDS = 2.0
# Workbench submits /reboot max through the same shared HTTP runtime that
# Core must quiesce. Let that single control request leave admission tracking
# before publishing the handoff; unrelated work remains a fail-fast blocker.
WORKBENCH_CONTROL_RELEASE_TIMEOUT_SECONDS = 2.0
# A committed cutover still owes the connector hand-over and the retirement of
# the swapped-in Workers. The host gives that tail this bounded window while it
# still owns a running loop, instead of letting loop shutdown cancel it midway.
COMMITTED_FINISH_DRAIN_TIMEOUT_SECONDS = 30.0

TARGETED_REBOOT_MODES = frozenset({"min", "same", "number"})
BROAD_REBOOT_MODES = frozenset({"max"})
# /reboot max replaces Core and the shared Function Worker, but the independent
# Remote supervisor keeps its own process and would otherwise stay on the code
# it started with. The follow-up restart below is bounded: it runs after the
# completion receipt is durable, it never changes the reboot outcome, and a
# Remote that is stopped or already current is left alone.
REMOTE_RESTART_AFTER_MAX_TIMEOUT_SECONDS = 180.0
REMOTE_RESTART_VERIFY_SECONDS = 30.0
REMOTE_RESTART_VERIFY_POLL_SECONDS = 0.5
# Catch-up results that must reach the operator instead of staying in a
# receipt nobody reads: they become a warning on the operation projection.
REMOTE_RESTART_PROBLEM_STATES = frozenset({"failed", "unconfirmed"})
# A queued catch-up is projected as ``pending`` so a reader keeps observing
# until the task records its outcome. The promise is bounded: a marker left
# behind by a Core that died mid-catch-up must not look pending for ever.
REMOTE_RESTART_PENDING_MAX_AGE_SECONDS = (
    REMOTE_RESTART_AFTER_MAX_TIMEOUT_SECONDS + REMOTE_RESTART_VERIFY_SECONDS + 90.0
)
# Handing captured work back runs between the completion receipt and the
# restart itself, one Agent and one bounded restore request at a time, so the
# whole loop can outlast the promise's own age budget. While it runs the Core is
# demonstrably alive and the catch-up is still coming, so the promise is
# refreshed instead of silently expiring into a terminal ``unconfirmed`` that a
# reader would stop observing — and that the backend would then contradict.
REMOTE_RESTART_PENDING_HEARTBEAT_SECONDS = 60.0
# A hand-back that never returns must not hold the promise open for ever: past
# this point the marker is allowed to expire like any other abandoned promise.
REMOTE_RESTART_HANDBACK_MAX_SECONDS = 900.0


def _remote_restart_clock(marker: Mapping[str, Any]) -> float:
    """The latest moment the catch-up promise was proven to be alive."""

    latest = 0.0
    for key in ("started_at", "heartbeat_at", "queued_at"):
        try:
            value = float(marker.get(key) or 0)
        except (TypeError, ValueError):
            value = 0.0
        if value > latest:
            latest = value
    return latest


def remote_restart_pending_expired(
    marker: Any, *, now: float | None = None
) -> bool:
    """One verdict for both readers and the restart that would contradict them.

    The projection turns an aged ``pending`` into a terminal ``unconfirmed``;
    the catch-up admission must apply the very same rule, otherwise a client
    that already read the terminal state stops observing and the restart cuts
    the gateway behind its back.
    """

    if not isinstance(marker, Mapping):
        return False
    if str(marker.get("status") or "") != "pending":
        return False
    clock = _remote_restart_clock(marker)
    reference = time.time() if now is None else float(now)
    return clock <= 0 or reference - clock > REMOTE_RESTART_PENDING_MAX_AGE_SECONDS
# A delayed reboot waits for a quiet instance instead of rejecting busy Agents.
# The wait is always bounded, and it only ever observes: no route is fenced and
# admission stays open, so an instance that never calms down keeps serving.
REBOOT_DELAY_DEFAULT_SECONDS = 1800.0
REBOOT_DELAY_MAX_SECONDS = 21600.0
# A turn that just finished must not be allowed to hand over to its next turn
# inside the cutover, so the whole target set has to stay quiet for this long.
REBOOT_DELAY_IDLE_WINDOW_SECONDS = 15.0
REBOOT_DELAY_POLL_SECONDS = 2.0
REBOOT_DELAY_MIN_RECHECK_SECONDS = 0.05
# A forced stop is confirmed by observation, never by the /stop reply alone.
REBOOT_FORCE_STOP_CONFIRM_SECONDS = 20.0
REBOOT_FORCE_STOP_POLL_SECONDS = 0.5
# Core giving up on a /stop reply is not the stop having finished: the Worker
# keeps running the command it already accepted. That stop's record is only
# evidence once the stop itself comes to rest, so a hand-back that cannot wait
# inline keeps reading the record for this long instead of trusting a mid-flight
# snapshot.
REBOOT_FORCE_SETTLE_POLL_SECONDS = 0.5
REBOOT_FORCE_SETTLE_TIMEOUT_SECONDS = reboot_capture.CAPTURE_MAX_AGE_SECONDS


def _read_captures(
    bridge_home: Any,
    operation_id: str,
    names: tuple[str, ...],
) -> tuple[
    dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[str]
]:
    """What each target's stop wrote: finished records, unfinished ones, and none.

    A target with no finished record is unknown, never "nothing to restore": an
    armed capture writes nothing yet, and a record the stop could not finish
    writing says so instead of claiming the work is safe.  An unfinished record
    is still evidence of what it had already stored before the stop failed, so it
    is returned separately rather than thrown away.
    """
    records: dict[str, dict[str, Any]] = {}
    unfinished: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for name in names:
        path = reboot_capture.capture_path(bridge_home, operation_id, name)
        payload = reboot_capture.read_capture(path) if path is not None else None
        if not reboot_capture.is_complete(payload):
            missing.append(name)
            if isinstance(payload, dict):
                unfinished[name] = payload
            continue
        records[name] = payload
    return records, unfinished, missing


def _settled_record(payload: Mapping[str, Any] | None) -> bool:
    """A record whose stop has come to rest: it can no longer take work.

    ``stopped`` is a stop that finished and ``incomplete`` one that failed and
    said so. ``recording`` is a record that is still being written, so it may
    grow: it says nothing final about what the stop removed.
    """
    if not isinstance(payload, Mapping):
        return False
    return str(payload.get("phase") or "") in {"stopped", "incomplete"}


def _manifest_unconfirmed(agents: Mapping[str, Mapping[str, Any]]) -> int:
    """How many items the manifest still records as not restored."""
    return sum(
        len([item for item in entries if isinstance(item, Mapping)])
        for payload in agents.values()
        for entries in payload.values()
        if isinstance(entries, (list, tuple))
    )


def _stop_may_still_run(exc: BaseException) -> bool:
    """A reply we stopped waiting for, versus a stop that is gone.

    A timeout only ends Core's local wait: the Worker is still executing the
    command it accepted. Every other failure (a broken pipe, a dead Worker)
    ends the stop itself, so its record cannot grow after this point.
    """
    return isinstance(exc, (TimeoutError, asyncio.TimeoutError))


def _capture_payloads(
    records: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Normalise the per-target records into the manifest's agent payloads."""
    payloads: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for name, record in records.items():
        unconfirmed = [
            dict(item)
            for item in (record.get("unconfirmed") or ())
            if isinstance(item, Mapping)
        ]
        # A planned cancellation that never got the Scheduler's receipt is not
        # evidence the message was removed, so it is not restored (that could
        # schedule it twice); it stays visible instead of disappearing.
        unconfirmed.extend(
            {"kind": "delayed", "entry": dict(item), "reason": "cancel_not_confirmed"}
            for item in (record.get("delayed_planned") or ())
            if isinstance(item, Mapping)
        )
        payloads[str(name)] = {
            "pending": [
                dict(item)
                for item in (record.get("pending") or ())
                if isinstance(item, Mapping)
            ],
            "delayed": [
                dict(item)
                for item in (record.get("delayed") or ())
                if isinstance(item, Mapping)
            ],
            "interrupted": [
                dict(item)
                for item in (record.get("interrupted") or ())
                if isinstance(item, Mapping)
            ],
            "unconfirmed": unconfirmed,
            "unknown": [],
        }
    return payloads


def _unknown_entry(
    operation_id: str,
    agent: str,
    reason: str,
    **detail: Any,
) -> dict[str, Any]:
    """One thing this operation could not prove anything about.

    It names the Agent and keeps the original prompt, so "unknown" is a fact an
    operator can act on, never an empty list standing in for "nothing happened".
    """
    entry = {"agent": str(agent), "operation_id": str(operation_id)}
    entry.update({key: value for key, value in detail.items() if value is not None})
    return {"kind": "capture", "reason": str(reason), "entry": entry}


def _prompt_projection(entries: Iterable[Any]) -> list[dict[str, Any]]:
    """Keep enough of each original entry to act on it, prompts included."""
    projected: list[dict[str, Any]] = []
    for entry in entries or ():
        if not isinstance(entry, Mapping):
            continue
        projected.append(
            {
                key: entry[key]
                for key in ("request_id", "chat_id", "session_id", "prompt")
                if key in entry
            }
        )
    return projected


def _recoverable_payload(
    operation_id: str,
    name: str,
    payload: Mapping[str, Any],
) -> dict[str, list[dict[str, Any]]]:
    """What an unfinished record can still hand back, and what it cannot.

    The stops write before they remove, so everything listed here was at least
    attempted: a turn is re-run, a queued request is re-admitted (admission
    itself refuses one that survived), and a cancellation the Scheduler really
    confirmed is put back the same way a finished record restores it.  Only a
    planned-but-unconfirmed cancellation stays unknown, because restoring it
    could schedule a message that still exists.
    """
    pending = [dict(item) for item in (payload.get("pending") or ()) if isinstance(item, Mapping)]
    delayed = [dict(item) for item in (payload.get("delayed") or ()) if isinstance(item, Mapping)]
    planned = [
        dict(item)
        for item in (payload.get("delayed_planned") or ())
        if isinstance(item, Mapping)
    ]
    interrupted = [
        dict(item) for item in (payload.get("interrupted") or ()) if isinstance(item, Mapping)
    ]
    unconfirmed = [
        dict(item) for item in (payload.get("unconfirmed") or ()) if isinstance(item, Mapping)
    ]
    for entry in planned:
        # A listed cancellation is not a confirmed one, so putting it back could
        # schedule it twice. It stays visible instead of being restored.
        unconfirmed.append(
            {"kind": "delayed", "entry": dict(entry), "reason": "cancel_not_confirmed"}
        )
    return {
        "pending": pending,
        "delayed": delayed,
        "interrupted": interrupted,
        "unconfirmed": unconfirmed,
        "unknown": [
            _unknown_entry(
                operation_id,
                name,
                "capture_incomplete",
                phase=payload.get("phase"),
                error=payload.get("error") or None,
                pending=_prompt_projection(pending),
                interrupted=_prompt_projection(interrupted),
                delayed=_prompt_projection([*delayed, *planned]),
            )
        ],
    }


def _resolve_restart_targets(kernel, restart: Mapping[str, Any]) -> tuple[str, ...]:
    """Resolve an immutable target set; invalid input never widens scope."""

    mode = restart.get("mode", "same")
    requesting_agent = restart.get("agent_name")
    agent_number = restart.get("agent_number")
    if mode in {"min", "same"}:
        if not isinstance(requesting_agent, str) or not requesting_agent.strip():
            raise ValueError("agent reboot requires a requesting agent")
        targets = (requesting_agent,)
    elif mode == "number":
        if not isinstance(agent_number, int) or isinstance(agent_number, bool):
            raise ValueError("number reboot requires an integer agent number")
        names = kernel.configured_agent_names()
        index = agent_number - 1
        if not 0 <= index < len(names):
            raise ValueError(f"agent number {agent_number} is outside 1–{len(names)}")
        targets = (names[index],)
    elif mode in BROAD_REBOOT_MODES:
        targets = tuple(dict.fromkeys(runtime.name for runtime in kernel.runtimes))
    elif mode == "group":
        supplied = restart.get("targets")
        if (
            not isinstance(supplied, (list, tuple))
            or not supplied
            or len(supplied) > 100
        ):
            raise ValueError("group reboot requires an explicit bounded target list")
        configured = kernel.configured_agent_names()
        if any(
            not isinstance(name, str) or name not in configured for name in supplied
        ):
            raise ValueError("group reboot contains an unknown target")
        targets = tuple(dict.fromkeys(supplied))
    else:
        raise ValueError(f"unknown reboot mode: {mode!r}")
    if mode in TARGETED_REBOOT_MODES and len(targets) != 1:
        raise ValueError(f"targeted reboot resolved to {len(targets)} agents")
    return targets


class RebootManager:
    """Adopt Function generations without replacing the Core process."""

    def __init__(self, kernel, console_handler):
        self.kernel = kernel
        self.console_handler = console_handler
        self.receipts = RebootReceipts(
            getattr(getattr(kernel, "paths", None), "bridge_home", None)
        )
        self.active_operation = None
        self._delay_tasks: dict[str, asyncio.Task] = {}
        self._force_tasks: dict[str, asyncio.Task] = {}
        # Stops that answered nothing but are still running: their hand-back
        # stays open until the record says the stop has come to rest.
        self._settle_tasks: dict[str, asyncio.Task] = {}
        # One per operation: the manifest is the whole operation's, so late
        # hand-backs merge into it one at a time.
        self._settle_locks: dict[str, asyncio.Lock] = {}
        self.delivery_task = None
        self.delivery_lock = asyncio.Lock()
        self.receipt_fault = False
        self._delivery_wake = asyncio.Event()
        self._operation_metrics: dict[str, dict[str, dict[str, float | int]]] = {}
        # /reboot max leaves the supervised Remote on whatever code it started
        # with. These are the post-receipt catch-up tasks; the reboot has
        # already finished when they run, so they never gate its outcome.
        self._remote_restart_tasks: set[asyncio.Task] = set()

    def _metrics_for(self, record: Mapping[str, Any]) -> dict[str, dict[str, float | int]]:
        operation_id = str(record["id"])
        return self._operation_metrics.setdefault(
            operation_id,
            {
                "stage_timings_ms": {
                    name: float((record.get("stage_timings_ms") or {}).get(name, 0.0))
                    for name in REBOOT_TIMING_STAGES
                },
                "work_counts": {
                    name: int((record.get("work_counts") or {}).get(name, 0))
                    for name in REBOOT_WORK_COUNTS
                },
            },
        )

    def _record_stage(
        self,
        record: Mapping[str, Any],
        name: str,
        started: float,
    ) -> None:
        metrics = self._metrics_for(record)
        timings = metrics["stage_timings_ms"]
        timings[name] = round(
            float(timings.get(name, 0.0))
            + max(0.0, (time.perf_counter() - started) * 1000),
            1,
        )

    def _metrics_snapshot(self, record: Mapping[str, Any]) -> dict[str, Any]:
        metrics = self._metrics_for(record)
        return {
            "stage_timings_ms": dict(metrics["stage_timings_ms"]),
            "work_counts": dict(metrics["work_counts"]),
        }

    def _new_receipt(self, restart, targets=None):
        if targets is None:
            try:
                targets = _resolve_restart_targets(self.kernel, restart)
            except ValueError:
                targets = ()
        names = {
            handle.name: str(handle.get_display_name())[:120]
            for handle in self.kernel.runtimes
            if handle.name in targets
        }
        return self.receipts.create(
            source=str(restart.get("agent_name") or ""),
            targets=targets,
            display_names=names,
            mode=str(restart.get("mode") or "same"),
            origin=restart.get("origin"),
            locale=ui_language.normalize_locale(restart.get("locale")),
            request_key=restart.get("request_key"),
        )

    def submit(self, restart):
        """Durably acknowledge one exact request before waking the execution loop."""
        if restart.get("cancel"):
            return self.cancel_waiting()
        if self.receipt_fault:
            return {"accepted": False, "reason": "storage"}
        try:
            previous = self.receipts.by_request(
                restart.get("agent_name"), restart.get("request_key")
            )
        except (OSError, ValueError):
            return {"accepted": False, "reason": "storage"}
        if previous is not None:
            return {
                "accepted": True,
                "duplicate": True,
                "record": previous,
                "operation": self._operation_projection(previous),
            }
        raw_delay = restart.get("delay_seconds")
        if raw_delay is None:
            delay_seconds = 0.0
        elif (
            isinstance(raw_delay, bool)
            or not isinstance(raw_delay, (int, float))
            or not 0 < float(raw_delay) <= REBOOT_DELAY_MAX_SECONDS
        ):
            return {"accepted": False, "reason": "invalid_scope"}
        else:
            delay_seconds = float(raw_delay)
        if (
            self.active_operation
            or getattr(self.kernel, "_restart_request", None) is not None
            or getattr(self.kernel, "_handoff_draining", False)
            or getattr(self.kernel, "is_stopping", False)
        ):
            return {"accepted": False, "reason": "busy"}
        try:
            targets = _resolve_restart_targets(self.kernel, restart)
            handles = self._target_handles(targets)
            if not targets:
                raise ValueError("empty reboot scope")
        except ValueError:
            return {"accepted": False, "reason": "invalid_scope"}
        if any(handle._cutover for handle in handles.values()):
            return {"accepted": False, "reason": "busy"}
        try:
            record = self._new_receipt(restart, targets)
        except (OSError, ValueError):
            return {"accepted": False, "reason": "storage"}
        if delay_seconds:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return {"accepted": False, "reason": "unexpected"}
            try:
                record = self._reserve_delay_wait(record, delay_seconds)
            except (OSError, ValueError):
                try:
                    self._finish(record, "rejected", reason="storage")
                except (OSError, ValueError):
                    pass
                return {"accepted": False, "reason": "storage"}
            # The receipt is the queue entry: admission stays open, no route is
            # fenced and no Worker is touched until the wait actually ends.
            self.active_operation = record["id"]
            self._delay_tasks[record["id"]] = loop.create_task(
                self._wait_for_idle_then_restart(restart, record, targets, handles)
            )
            bridge_logger.info(
                "Reboot queued until idle: operation=%s source=%s mode=%s "
                "targets=%s limit=%.0fs",
                record["id"],
                record["source_agent"],
                record["mode"],
                record["targets"],
                delay_seconds,
            )
            return {
                "accepted": True,
                "waiting": True,
                "record": record,
                "operation": self._operation_projection(record),
            }
        if restart.get("force") is True:
            # A forced reboot stops busy Agents before the cutover, so it runs
            # as a task: the receipt exists first, and the stop is observed
            # instead of assumed.
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return {"accepted": False, "reason": "unexpected"}
            self.active_operation = record["id"]
            try:
                self.receipts.update(record["id"], phase="stopping_targets")
            except (OSError, ValueError):
                self._finish(record, "rejected", reason="storage")
                self.active_operation = None
                return {"accepted": False, "reason": "storage"}
            task = loop.create_task(
                self._force_stop_then_cutover(restart, record, targets, handles)
            )
            self._force_tasks[record["id"]] = task
            task.add_done_callback(
                lambda _task, operation=record["id"]: self._force_tasks.pop(
                    operation, None
                )
            )
            bridge_logger.info(
                "Reboot force accepted: operation=%s source=%s mode=%s targets=%s",
                record["id"],
                record["source_agent"],
                record["mode"],
                record["targets"],
            )
            return {
                "accepted": True,
                "stopping": True,
                "record": record,
                "operation": self._operation_projection(record),
            }
        # Admission is intentionally non-disruptive.  The accepted receipt and
        # origin-visible start notice must exist before any selected route is
        # fenced; otherwise Workbench can only discover the start after the
        # target Worker returns.
        self.kernel._restart_request = {
            **restart,
            "operation_id": record["id"],
            "targets": record["targets"],
        }
        self.kernel.shutdown_event.set()
        bridge_logger.info(
            "Reboot accepted: operation=%s source=%s mode=%s targets=%s",
            record["id"],
            record["source_agent"],
            record["mode"],
            record["targets"],
        )
        return {
            "accepted": True,
            "record": record,
            "operation": self._operation_projection(record),
        }

    def _reserve_delay_wait(self, record, delay_seconds: float):
        """Record the bounded wait on the receipt before the first observation."""
        now = time.time()
        self.receipts.update(
            record["id"],
            phase="waiting_idle",
            wait_limits={
                "delay_seconds": float(delay_seconds),
                "idle_window_seconds": float(REBOOT_DELAY_IDLE_WINDOW_SECONDS),
                "deadline": now + float(delay_seconds),
            },
        )
        return self.receipts.get(record["id"])

    def cancel_waiting(self):
        """Drop a queued reboot that never reached the cutover; no side effects."""
        operation_id = self.active_operation
        if not operation_id or operation_id not in self._delay_tasks:
            return {"accepted": False, "reason": "not_waiting"}
        record = self.receipts.get(operation_id)
        if record is not None and str(record.get("phase") or "") == "stopping_targets":
            # A forced reboot is already stopping Agents: no longer cancellable.
            return {"accepted": False, "reason": "not_waiting"}
        task = self._delay_tasks.pop(operation_id)
        task.cancel()
        if self.active_operation == operation_id:
            self.active_operation = None
        if record is None:
            return {"accepted": False, "reason": "not_waiting"}
        bridge_logger.info("Reboot wait cancelled by request: operation=%s", operation_id)
        self._finish(
            record,
            "rejected",
            reason="delay_cancelled",
            busy_targets=list(record.get("busy_targets") or ()),
        )
        return {
            "accepted": True,
            "record": self.receipts.get(operation_id) or record,
            "operation": self._operation_projection(
                self.receipts.get(operation_id) or record
            ),
        }

    async def _wait_for_idle_then_restart(
        self,
        restart: Mapping[str, Any],
        record: Mapping[str, Any],
        targets: tuple[str, ...],
        handles: Mapping[str, AgentRuntimeHandle],
    ) -> bool:
        """Hold an accepted reboot until the whole target set has gone quiet.

        This only observes. Admission stays open, no route is fenced and no
        Worker is touched, so a request that is never satisfiable expires
        instead of degrading the instance that is still serving.
        """
        operation_id = str(record["id"])
        limits = dict(record.get("wait_limits") or {})
        idle_window = float(
            limits.get("idle_window_seconds") or REBOOT_DELAY_IDLE_WINDOW_SECONDS
        )
        delay_budget = float(limits.get("delay_seconds") or 0.0)
        if delay_budget <= 0:
            delay_budget = max(0.0, float(limits.get("deadline") or 0.0) - time.time())
        # The wait itself is measured on a monotonic clock: a wall-clock jump
        # must neither shorten nor extend the budget the caller was promised.
        started = time.monotonic()
        handed_off = False
        idle_since: float | None = None
        busy_targets: list[str] = []
        unavailable_targets: list[str] = []
        try:
            while True:
                activity, unavailable_targets = await self._observe_target_activity(
                    targets, handles
                )
                busy_targets = [
                    name
                    for name, (generating, queue_depth, detached) in activity.items()
                    if generating or queue_depth or detached
                ]
                now = time.monotonic()
                remaining = started + delay_budget - now
                # Expiry is decided before the idle window. A metadata read is
                # allowed to consume the rest of the budget, but an observation
                # that returns past the deadline must never start a restart.
                if remaining <= 0:
                    if restart.get("force") is True:
                        bridge_logger.info(
                            "Reboot wait expired; forcing busy targets: "
                            "operation=%s busy=%s unavailable=%s",
                            operation_id,
                            busy_targets,
                            unavailable_targets,
                        )
                        handed_off = await self._force_stop_then_cutover(
                            restart,
                            record,
                            targets,
                            handles,
                            busy_targets=list(busy_targets),
                            unavailable_targets=list(unavailable_targets),
                        )
                        return handed_off
                    bridge_logger.info(
                        "Reboot wait expired before idle: operation=%s "
                        "busy=%s unavailable=%s",
                        operation_id,
                        busy_targets,
                        unavailable_targets,
                    )
                    self._finish(
                        record,
                        "rejected",
                        reason="idle_timeout",
                        busy_targets=list(busy_targets),
                        activity_targets=list(unavailable_targets),
                    )
                    return False
                if busy_targets or unavailable_targets:
                    idle_since = None
                elif idle_since is None:
                    idle_since = now
                    bridge_logger.info(
                        "Reboot wait: all targets idle, holding window | "
                        "operation=%s window=%.0fs",
                        operation_id,
                        idle_window,
                    )
                if idle_since is not None and now - idle_since >= idle_window:
                    break
                await asyncio.sleep(
                    min(
                        REBOOT_DELAY_POLL_SECONDS,
                        max(REBOOT_DELAY_MIN_RECHECK_SECONDS, remaining),
                    )
                )
            self.kernel._restart_request = {
                **restart,
                "operation_id": operation_id,
                "targets": record["targets"],
            }
            bridge_logger.info(
                "Reboot wait satisfied; starting cutover | operation=%s", operation_id
            )
            self.kernel.shutdown_event.set()
            handed_off = True
            return True
        except asyncio.CancelledError:
            if operation_id in self._delay_tasks:
                self._delay_tasks.pop(operation_id, None)
                self._finish(
                    record,
                    "rejected",
                    reason="delay_cancelled",
                    busy_targets=list(busy_targets),
                    activity_targets=list(unavailable_targets),
                )
            raise
        finally:
            self._delay_tasks.pop(operation_id, None)
            if not handed_off and self.active_operation == operation_id:
                self.active_operation = None

    async def _force_stop_then_cutover(
        self,
        restart: Mapping[str, Any],
        record: Mapping[str, Any],
        targets: tuple[str, ...],
        handles: Mapping[str, AgentRuntimeHandle],
        *,
        busy_targets: list[str] | None = None,
        unavailable_targets: list[str] | None = None,
    ) -> bool:
        """Capture queued work, stop what still runs, then start the cutover.

        Every stop is confirmed by a fresh observation. If a target is still
        busy at the deadline the reboot is rejected and the old instance keeps
        serving: a forced reboot never trades a lost Agent for a restart.
        """
        operation_id = str(record["id"])
        try:
            self.receipts.update(operation_id, phase="stopping_targets")
        except (OSError, ValueError):
            self._finish(record, "rejected", reason="storage")
            if self.active_operation == operation_id:
                self.active_operation = None
            return False
        if busy_targets is None or unavailable_targets is None:
            activity, missing = await self._observe_target_activity(targets, handles)
            busy_targets = [
                name
                for name, (generating, depth, detached) in activity.items()
                if generating or depth or detached
            ]
            unavailable_targets = list(missing or ())
        stop_targets = list(
            dict.fromkeys([*(busy_targets or ()), *(unavailable_targets or ())])
        )
        # One unreachable Worker must not abandon the whole reboot: it has no
        # queue this stop can drain, so it is not stopped and its work is written
        # down as unknown while every other target is still stopped.
        unknown_targets: dict[str, dict[str, Any]] = {
            name: _unknown_entry(operation_id, name, "target_unavailable")
            for name in stop_targets
            if name in (unavailable_targets or ())
        }
        # Arm the record before anything is removed. Each target's stop writes
        # down exactly what it takes, at the point it takes it: no queue
        # difference is interpreted afterwards, which is the only way to tell a
        # finished request from a removed one and to see work enqueued after the
        # arm. An Agent that cannot be armed is not stopped at all.
        armed_targets: list[str] = []
        for name in stop_targets:
            if name in unknown_targets:
                continue
            handle = handles.get(name)
            if handle is None:
                unknown_targets[name] = _unknown_entry(
                    operation_id, name, "worker_not_isolated"
                )
                continue
            try:
                armed = dict(await handle.arm_reboot_capture(operation_id) or {})
            except Exception:
                armed = {}
            if not armed.get("armed"):
                bridge_logger.warning(
                    "Reboot force: capture could not be armed, nothing stopped | "
                    "operation=%s agent=%s",
                    operation_id,
                    name,
                )
                # Nothing is stopped here, so no target may keep this
                # operation's capture: an armed record would swallow a later
                # user /stop as work this reboot removed.
                await self._disarm_captures(
                    operation_id, [*armed_targets, name], handles
                )
                self._finish(
                    record,
                    "rejected",
                    reason="force_capture_failed",
                    busy_targets=[name],
                )
                if self.active_operation == operation_id:
                    self.active_operation = None
                return False
            armed_targets.append(name)
        # Targets whose /stop never answered: the Worker may still be removing
        # work inside the record this operation armed.
        may_still_run: dict[str, str] = {}
        for name in armed_targets:
            handle = handles.get(name)
            if handle is None:
                continue
            try:
                await handle.execute_slash_command(
                    "/stop",
                    source_channel="reboot",
                    # The stop binds to this operation's record and to nothing
                    # else, so a later user /stop cannot claim it.
                    session_metadata={"_hashi_reboot_operation_id": operation_id},
                )
            except Exception as exc:
                # The rest of the targets are still stopped: the failure is kept
                # as an unknown for this Agent, and the confirmation below still
                # refuses a cutover over work that was never recorded.
                if _stop_may_still_run(exc):
                    # Core stopped waiting; the Worker did not stop working.
                    # What its record says right now is a mid-flight snapshot.
                    may_still_run[name] = type(exc).__name__
                    bridge_logger.warning(
                        "Reboot force: stop still running after the wait ended | "
                        "operation=%s agent=%s",
                        operation_id,
                        name,
                    )
                    continue
                unknown_targets[name] = _unknown_entry(
                    operation_id, name, "stop_request_failed"
                )
                bridge_logger.warning(
                    "Reboot force: stop request failed | operation=%s agent=%s",
                    operation_id,
                    name,
                )
        # What the stops recorded, read from disk: the worker wrote it before it
        # removed anything, so it survives the worker itself.
        bridge_home = getattr(getattr(self.kernel, "paths", None), "bridge_home", None)
        records, unfinished, missing = _read_captures(
            bridge_home, operation_id, tuple(armed_targets)
        )
        recorded = _capture_payloads(records)
        # What an aborted cutover hands back: the finished records verbatim, and
        # what the failed ones had already stored before the stop died. A stop
        # that is still running is neither: its record can still grow, so this
        # snapshot is not what it took. It is named as unsettled and handed back
        # once, from the record the stop finally leaves behind.
        hand_back: dict[str, dict[str, list[dict[str, Any]]]] = {}
        deferred: dict[str, dict[str, Any]] = {}
        for name in armed_targets:
            if name in records:
                hand_back[name] = _capture_payloads({name: records[name]})[name]
                continue
            payload = unfinished.get(name)
            if name in may_still_run and not _settled_record(payload):
                deferred[name] = dict(payload or {})
                unknown_targets[name] = _unknown_entry(
                    operation_id,
                    name,
                    "stop_unsettled",
                    error=may_still_run[name],
                    phase=(payload or {}).get("phase"),
                    pending=_prompt_projection((payload or {}).get("pending") or ()),
                    interrupted=_prompt_projection(
                        (payload or {}).get("interrupted") or ()
                    ),
                    delayed=_prompt_projection(
                        [
                            *((payload or {}).get("delayed") or ()),
                            *((payload or {}).get("delayed_planned") or ()),
                        ]
                    ),
                )
                hand_back[name] = {
                    "pending": [],
                    "delayed": [],
                    "interrupted": [],
                    "unconfirmed": [],
                    "unknown": [unknown_targets[name]],
                }
                continue
            if payload is not None:
                hand_back[name] = _recoverable_payload(operation_id, name, payload)
        for name, entry in unknown_targets.items():
            hand_back.setdefault(name, {"unknown": [entry]})
        if missing:
            # Unknown is not "nothing to restore": the old instance keeps serving
            # and every record that does exist stays on disk for the hand-back.
            bridge_logger.warning(
                "Reboot force: stop record missing, cutover abandoned | "
                "operation=%s agents=%s",
                operation_id,
                sorted(missing),
            )
            self._finish(
                record,
                "rejected",
                reason="force_capture_unconfirmed",
                busy_targets=sorted(missing),
                unknown_targets=sorted(unknown_targets),
            )
            if self.active_operation == operation_id:
                self.active_operation = None
            await self._hand_back_after_abort(
                operation_id, hand_back, stop_targets, handles
            )
            # A stop still running has no final record, so it always lands here:
            # the cutover never proceeds over it, and its hand-back stays open.
            self._watch_unsettled_stops(operation_id, deferred, handles)
            return False
        if stop_targets:
            # A target this operation never stopped cannot be confirmed stopped,
            # so waiting on it would only hide the fact that its work is unknown.
            never_stopped = set(unknown_targets) - set(armed_targets)
            deadline = time.monotonic() + REBOOT_FORCE_STOP_CONFIRM_SECONDS
            while True:
                activity, missing = await self._observe_target_activity(targets, handles)
                still_busy = [
                    name
                    for name, (generating, depth, detached) in activity.items()
                    if (generating or depth or detached) and name not in never_stopped
                ] + [name for name in (missing or ()) if name not in never_stopped]
                if not still_busy:
                    break
                if time.monotonic() >= deadline:
                    bridge_logger.warning(
                        "Reboot force: stop unconfirmed, keeping the old instance | "
                        "operation=%s agents=%s",
                        operation_id,
                        sorted(set(still_busy)),
                    )
                    self._finish(
                        record,
                        "rejected",
                        reason="force_stop_unconfirmed",
                        busy_targets=sorted(set(still_busy)),
                        unknown_targets=sorted(unknown_targets),
                    )
                    if self.active_operation == operation_id:
                        self.active_operation = None
                    # Whatever did stop goes back into the queue that still serves.
                    await self._hand_back_after_abort(
                        operation_id, hand_back, stop_targets, handles
                    )
                    return False
                await asyncio.sleep(REBOOT_FORCE_STOP_POLL_SECONDS)
        resumed: dict[str, dict[str, list[dict[str, Any]]]] = dict(recorded)
        for name, entry in unknown_targets.items():
            # "Unknown" is written down as unknown: an empty set of buckets would
            # claim the new generation that this Agent had nothing to lose.
            resumed.setdefault(name, {"unknown": [entry]})
        try:
            manifest = self._write_resume_manifest(
                operation_id, resumed, phase="stopped"
            )
        except OSError:
            bridge_logger.warning(
                "Reboot force: stop record not stored, cutover abandoned | "
                "operation=%s",
                operation_id,
            )
            self._finish(
                record,
                "rejected",
                reason="force_manifest_unavailable",
                unknown_targets=sorted(unknown_targets),
            )
            if self.active_operation == operation_id:
                self.active_operation = None
            await self._hand_back_after_abort(
                operation_id, hand_back, stop_targets, handles
            )
            return False
        request = {
            **restart,
            "operation_id": operation_id,
            "targets": record["targets"],
        }
        if manifest is not None:
            request["resume_manifest"] = str(manifest)
            self.receipts.update(operation_id, resume_manifest=str(manifest))
        if unknown_targets:
            # The reboot goes ahead, but the receipt names the Agents whose work
            # nobody can prove: an operator reads it instead of guessing.
            try:
                self.receipts.update(
                    operation_id, unknown_targets=sorted(unknown_targets)
                )
            except (OSError, ValueError):
                bridge_logger.warning(
                    "Reboot force: unknown Agents not receipted | operation=%s",
                    operation_id,
                )
        self.kernel._restart_request = request
        bridge_logger.info(
            "Reboot force: cutover starting | operation=%s stopped=%s",
            operation_id,
            stop_targets,
        )
        self.kernel.shutdown_event.set()
        return True

    def _resume_manifest_path(self, operation_id: str) -> Path | None:
        bridge_home = getattr(getattr(self.kernel, "paths", None), "bridge_home", None)
        if not bridge_home:
            return None
        return Path(bridge_home) / "state" / "reboot_resume" / f"{operation_id}.json"

    @staticmethod
    def _manifest_agents(
        manifest: Mapping[str, Any],
    ) -> dict[str, dict[str, list[dict[str, Any]]]]:
        agents: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for name, payload in dict(manifest.get("agents") or {}).items():
            if not isinstance(payload, Mapping):
                continue
            interrupted = payload.get("interrupted")
            agents[str(name)] = {
                "pending": [
                    dict(item)
                    for item in (payload.get("pending") or ())
                    if isinstance(item, Mapping)
                ],
                "delayed": [
                    dict(item)
                    for item in (payload.get("delayed") or ())
                    if isinstance(item, Mapping)
                ],
                "interrupted": (
                    [
                        dict(item)
                        for item in interrupted
                        if isinstance(item, Mapping)
                    ]
                    if isinstance(interrupted, (list, tuple))
                    else []
                ),
                "unconfirmed": [
                    dict(item)
                    for item in (payload.get("unconfirmed") or ())
                    if isinstance(item, Mapping)
                ],
                # "Unknown" survives a manifest round-trip: dropping it here is
                # how the next resume would turn "we do not know" into "nothing".
                "unknown": [
                    dict(item)
                    for item in (payload.get("unknown") or ())
                    if isinstance(item, Mapping)
                ],
            }
        return agents

    def _discard_resume_manifest(self, operation_id: str) -> None:
        path = self._resume_manifest_path(operation_id)
        if path is not None:
            try:
                path.unlink()
            except OSError:
                pass
        self._discard_capture_files(operation_id)

    def _discard_capture_files(self, operation_id: str) -> None:
        """Drop the per-target stop records once the manifest carries them."""
        bridge_home = getattr(getattr(self.kernel, "paths", None), "bridge_home", None)
        directory = reboot_capture.capture_directory(bridge_home)
        if directory is None:
            return
        prefix = f"capture-{reboot_capture.safe_name(operation_id)}-"
        for path in directory.glob(f"{prefix}*.json"):
            try:
                path.unlink()
            except OSError:
                pass

    def _write_resume_manifest(
        self,
        operation_id: str,
        captured: Mapping[str, Mapping[str, Any]],
        *,
        phase: str,
    ) -> Path | None:
        """Store, atomically, the work this operation must hand back.

        Raises OSError: a manifest that cannot be stored is a reboot that must
        not proceed, so callers decide instead of losing the record silently.
        """
        agents = {
            name: payload
            for name, payload in self._manifest_agents({"agents": captured}).items()
            if any(payload.values())
        }
        if not agents:
            self._discard_resume_manifest(operation_id)
            return None
        path = self._resume_manifest_path(operation_id)
        if path is None:
            raise OSError("bridge home is unavailable")
        path.parent.mkdir(parents=True, exist_ok=True)
        staged = path.with_suffix(".tmp")
        staged.write_text(
            json.dumps(
                {
                    "operation_id": operation_id,
                    "phase": phase,
                    "created_at": time.time(),
                    "agents": agents,
                }
            ),
            encoding="utf-8",
        )
        os.replace(staged, path)
        return path

    async def _resume_agents(
        self,
        operation_id: str,
        agents: Mapping[str, Mapping[str, Any]],
        *,
        handles: Mapping[str, AgentRuntimeHandle] | None = None,
        discard_when_done: bool = True,
        persist_manifest: bool = True,
        record_resume: bool = True,
        residual_out: dict[str, dict[str, list[dict[str, Any]]]] | None = None,
    ) -> dict[str, int]:
        """Hand recorded work back, counting only confirmed admissions.

        ``persist_manifest=False`` keeps this call from writing the operation's
        manifest, and ``record_resume=False`` from overwriting its summary: a
        single Agent's late hand-back instead fills ``residual_out`` with what it
        could not put back, so the caller can merge that one entry into the
        manifest as it is by then.  Writing a one-Agent view over the whole
        manifest is how a later Agent used to erase another Agent's work.
        """
        totals = {"pending": 0, "turns": 0, "delayed": 0, "unconfirmed": 0}
        if not agents:
            if discard_when_done:
                self._discard_resume_manifest(operation_id)
            return totals
        if handles is None:
            try:
                handles = self._target_handles(tuple(agents))
            except ValueError:
                handles = {}
        remaining: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for name, payload in agents.items():
            pending = list(payload.get("pending") or ())
            delayed = list(payload.get("delayed") or ())
            interrupted = list(payload.get("interrupted") or ())
            # The stop already knows it could not confirm these; they are work we
            # cannot prove anything about, so they are kept and reported.
            unconfirmed = [
                dict(item)
                for item in (payload.get("unconfirmed") or ())
                if isinstance(item, Mapping)
            ]
            unknown = [
                dict(item)
                for item in (payload.get("unknown") or ())
                if isinstance(item, Mapping)
            ]
            # Delayed messages live in Core's Scheduler, so they are put back
            # here against the real schedule instead of through the Worker.
            delayed_resumed, delayed_unconfirmed = await self._restore_delayed(
                name, delayed
            )
            if not (pending or delayed or interrupted):
                # The stop took nothing this Agent can be asked to put back, and
                # an Agent whose record is unknown keeps saying so.
                if unconfirmed or delayed_unconfirmed or unknown:
                    remaining[name] = {
                        "unconfirmed": unconfirmed + delayed_unconfirmed,
                        "unknown": unknown,
                    }
                continue
            handle = handles.get(name)
            result: dict[str, Any] = {}
            failed = handle is None
            if handle is not None and (pending or interrupted):
                try:
                    result = dict(
                        await handle.resume_after_reboot(
                            pending,
                            interrupted=interrupted,
                            operation_id=operation_id,
                        )
                        or {}
                    )
                except Exception:
                    bridge_logger.warning(
                        "Reboot force: resume failed | operation=%s agent=%s",
                        operation_id,
                        name,
                    )
                    failed = True
                    result = {}
            confirmed = {
                "pending": int(result.get("pending_resumed") or 0),
                "delayed": delayed_resumed,
                "interrupted": int(result.get("turns_resumed") or 0),
            }
            totals["pending"] += confirmed["pending"]
            totals["delayed"] += confirmed["delayed"]
            totals["turns"] += confirmed["interrupted"]
            if delayed_unconfirmed:
                bridge_logger.warning(
                    "Reboot force: delayed messages not restored | operation=%s "
                    "agent=%s reasons=%s",
                    operation_id,
                    name,
                    [str(item.get("reason") or "") for item in delayed_unconfirmed],
                )
            # One bucket per kind: work that could not be put back is kept once,
            # where the next resume would retry it, never in two buckets.
            bucket: dict[str, list[dict[str, Any]]] = {
                "pending": [],
                "delayed": [
                    dict(item["entry"])
                    for item in delayed_unconfirmed
                    if isinstance(item.get("entry"), Mapping)
                ],
                "interrupted": [],
                "unconfirmed": unconfirmed,
                "unknown": unknown,
            }
            if failed:
                bucket.update(
                    {
                        "pending": pending,
                        "interrupted": interrupted,
                    }
                )
            else:
                for item in result.get("unconfirmed") or ():
                    if not isinstance(item, Mapping):
                        continue
                    entry = item.get("entry")
                    if not isinstance(entry, Mapping):
                        continue
                    kind = {"pending": "pending", "delayed": "delayed"}.get(
                        str(item.get("kind") or ""), "interrupted"
                    )
                    bucket[kind].append(dict(entry))
                # Work the Agent neither restored nor explained is unknown, never
                # restored: it stays recorded and shows up in the receipt.
                for kind, submitted in (
                    ("pending", pending),
                    ("delayed", delayed),
                    ("interrupted", interrupted),
                ):
                    explained = len(bucket[kind])
                    unknown = len(submitted) - confirmed[kind] - explained
                    if unknown <= 0:
                        continue
                    seen_markers = {
                        json.dumps(entry, sort_keys=True, default=str)
                        for entry in bucket[kind]
                    }
                    for entry in submitted:
                        if unknown <= 0:
                            break
                        marker = json.dumps(entry, sort_keys=True, default=str)
                        if marker in seen_markers:
                            continue
                        seen_markers.add(marker)
                        bucket[kind].append(dict(entry))
                        unknown -= 1
            if any(bucket.values()):
                remaining[name] = bucket
        # What is still recorded is exactly what is unconfirmed: count it from
        # the records that stay behind, so no item is counted twice and nothing
        # retained goes unreported.
        totals["unconfirmed"] = sum(
            len(entries)
            for payload in remaining.values()
            for entries in payload.values()
        )
        if remaining:
            # Name what could not be proven, not just how much: an operator has
            # to know which Agent to look at before the next reboot.
            bridge_logger.warning(
                "Reboot force: work not restored | operation=%s agents=%s",
                operation_id,
                {
                    name: sorted(
                        {
                            str(item.get("reason") or "unknown")
                            for item in payload.get("unknown") or ()
                        }
                    )
                    or sorted(kind for kind, entries in payload.items() if entries)
                    for name, payload in remaining.items()
                },
            )
        if residual_out is not None:
            residual_out.clear()
            residual_out.update(remaining)
        if persist_manifest:
            if remaining:
                # Work that is not confirmed stays recorded: never deleted, never
                # reported as restored.
                try:
                    self._write_resume_manifest(
                        operation_id, remaining, phase="stopped"
                    )
                except OSError:
                    bridge_logger.warning(
                        "Reboot force: unconfirmed work could not be re-recorded | "
                        "operation=%s",
                        operation_id,
                    )
            elif discard_when_done:
                self._discard_resume_manifest(operation_id)
        if operation_id and record_resume:
            try:
                self.receipts.update(operation_id, resume=dict(totals))
            except (OSError, ValueError):
                pass
        bridge_logger.info(
            "Reboot force: work restored | operation=%s pending=%s delayed=%s "
            "turns=%s unconfirmed=%s",
            operation_id,
            totals["pending"],
            totals["delayed"],
            totals["turns"],
            totals["unconfirmed"],
        )
        return totals

    async def resume_restored_work(self, restart: Mapping[str, Any]) -> dict[str, int]:
        """Re-queue what a forced reboot captured, once the new generation is up."""
        raw = restart.get("resume_manifest")
        totals = {"pending": 0, "turns": 0, "delayed": 0, "unconfirmed": 0}
        if not raw:
            return totals
        path = Path(str(raw))
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            bridge_logger.warning(
                "Reboot force: resume manifest unreadable | path=%s", raw
            )
            return totals
        operation_id = str(
            manifest.get("operation_id") or restart.get("operation_id") or ""
        )
        phase = str(manifest.get("phase") or "stopped")
        if phase != "stopped":
            # A capture-only record proves the work was listed, not that it was
            # removed. Restoring it would resurrect work that is still queued.
            bridge_logger.warning(
                "Reboot force: capture-only manifest, work not restored | "
                "operation=%s path=%s",
                operation_id,
                raw,
            )
            if operation_id:
                try:
                    self.receipts.update(
                        operation_id,
                        resume={"pending": 0, "turns": 0, "delayed": 0, "unconfirmed": 1},
                    )
                except (OSError, ValueError):
                    pass
            return totals
        return await self._resume_agents(
            operation_id, self._manifest_agents(manifest)
        )

    def _agent_stop_epoch(self, agent: str) -> int | None:
        """The fence the stop of ``agent`` left behind, read from its own store."""
        bridge_home = getattr(getattr(self.kernel, "paths", None), "bridge_home", None)
        if not bridge_home:
            return None
        try:
            return int(AgentStopFenceStore(stop_fence_path(bridge_home)).current(agent).epoch)
        except Exception:
            return None

    async def _restore_delayed(
        self,
        agent: str,
        entries: Sequence[Any],
    ) -> tuple[int, list[dict[str, Any]]]:
        """Put a stop's cancelled delayed records back through the real Scheduler.

        Only the schedule's own receipt counts. A record that cannot be put back
        stays recorded as unconfirmed instead of being reported as restored.
        """
        if not entries:
            return 0, []
        restore = getattr(
            getattr(self.kernel, "scheduler", None), "restore_delayed_message", None
        )
        epoch = self._agent_stop_epoch(agent)
        resumed = 0
        unconfirmed: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            record = dict(entry.get("record") or {}) or {
                key: value for key, value in entry.items() if key != "record"
            }
            record.setdefault("agent", agent)
            record.setdefault("due_at", entry.get("due_at"))
            delay_id = str(record.get("id") or entry.get("id") or "")
            if delay_id:
                record["id"] = delay_id
            reason = ""
            if not callable(restore):
                reason = "restore_unsupported"
            elif epoch is None:
                reason = "fence_unavailable"
            elif not delay_id or not record.get("prompt"):
                reason = "record_missing"
            else:
                # Same record, same id, same due time; only the fence reopened by
                # the stop is restamped so the message is accepted again.
                metadata = dict(record.get("request_metadata") or {})
                metadata["agent_stop_epoch"] = epoch
                record["request_metadata"] = metadata
                try:
                    if await restore(record):
                        resumed += 1
                        continue
                    reason = "not_scheduled"
                except Exception:
                    reason = "restore_failed"
            unconfirmed.append(
                {"kind": "delayed", "entry": dict(entry), "reason": reason}
            )
        return resumed, unconfirmed

    def _watch_unsettled_stops(
        self,
        operation_id: str,
        deferred: Mapping[str, Mapping[str, Any]],
        handles: Mapping[str, AgentRuntimeHandle],
    ) -> None:
        """Keep an unanswered stop's late work from being dropped.

        The abort above could not prove what that stop took, so nothing was
        handed back for it. The Worker is still running it: once its record
        comes to rest, what it really removed is put back exactly once.
        """
        if not deferred:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        deadline = loop.time() + REBOOT_FORCE_SETTLE_TIMEOUT_SECONDS
        for name in deferred:
            key = f"{operation_id}|{name}"
            task = loop.create_task(
                self._settle_unsettled_stop(
                    operation_id, name, handles.get(name), deadline
                )
            )
            self._settle_tasks[key] = task
            task.add_done_callback(
                lambda _task, settle_key=key, settle_op=operation_id: (
                    self._settle_task_done(settle_key, settle_op)
                )
            )

    async def _settle_unsettled_stop(
        self,
        operation_id: str,
        name: str,
        handle: AgentRuntimeHandle | None,
        deadline: float,
    ) -> None:
        """Hand back what an unanswered stop took, once that stop comes to rest."""
        bridge_home = getattr(getattr(self.kernel, "paths", None), "bridge_home", None)
        path = reboot_capture.capture_path(bridge_home, operation_id, name)
        loop = asyncio.get_running_loop()
        payload: Mapping[str, Any] | None = None
        while True:
            payload = reboot_capture.read_capture(path) if path is not None else None
            if _settled_record(payload):
                break
            if loop.time() >= deadline:
                # Still running after every reasonable wait: what it may have
                # taken stays unknown and its record stays on disk. A snapshot
                # is never presented as the final answer.
                bridge_logger.warning(
                    "Reboot force: stop never settled, its work stays unknown | "
                    "operation=%s agent=%s",
                    operation_id,
                    name,
                )
                async with self._settle_lock(operation_id):
                    self._record_late_restore(
                        operation_id,
                        name,
                        {"settled": False, "reason": "stop_never_settled"},
                    )
                return
            await asyncio.sleep(REBOOT_FORCE_SETTLE_POLL_SECONDS)
        if reboot_capture.is_complete(payload):
            hand = _capture_payloads({name: payload})[name]
        else:
            hand = _recoverable_payload(operation_id, name, payload)
        # Hand back outside the manifest lock: this is where the Worker is
        # awaited, and an Agent still working must never hold another Agent's
        # merge (or its own record watch) hostage.
        residual: dict[str, dict[str, list[dict[str, Any]]]] = {}
        try:
            totals = await self._resume_agents(
                operation_id,
                {name: hand},
                handles={name: handle} if handle is not None else {},
                discard_when_done=False,
                # The manifest covers every Agent of this operation, so this
                # single-Agent pass reports what it left behind instead of
                # writing a one-Agent copy over everyone else's outcome.
                persist_manifest=False,
                record_resume=False,
                residual_out=residual,
            )
        except Exception:
            bridge_logger.warning(
                "Reboot force: late hand-back failed | operation=%s agent=%s",
                operation_id,
                name,
            )
            return
        bridge_logger.info(
            "Reboot force: work restored after the stop settled | operation=%s "
            "agent=%s pending=%s delayed=%s turns=%s unconfirmed=%s",
            operation_id,
            name,
            totals["pending"],
            totals["delayed"],
            totals["turns"],
            totals["unconfirmed"],
        )
        # Retry only the disk merge. The Worker already received the hand-back.
        while True:
            async with self._settle_lock(operation_id):
                try:
                    merged = self._merge_manifest_agent(
                        operation_id, name, residual.get(name)
                    )
                except (OSError, ValueError) as exc:
                    if loop.time() >= deadline:
                        bridge_logger.warning(
                            "Reboot force: late result not recorded in the manifest | "
                            "operation=%s agent=%s error=%s",
                            operation_id,
                            name,
                            type(exc).__name__,
                        )
                        self._record_late_restore(
                            operation_id, name, {**totals, "manifest_recorded": False}
                        )
                        return
                else:
                    self._update_resume_summary(operation_id, name, totals, merged)
                    self._record_late_restore(operation_id, name, totals)
                    return
            await asyncio.sleep(
                min(REBOOT_FORCE_SETTLE_POLL_SECONDS, max(0, deadline - loop.time()))
            )

    def _record_late_restore(
        self,
        operation_id: str,
        name: str,
        result: Mapping[str, Any],
    ) -> None:
        """Name, on the receipt, what came back after the abort was reported."""
        try:
            current = self.receipts.get(operation_id) or {}
        except (OSError, ValueError):
            current = {}
        late = dict(current.get("late_restore") or {})
        late[name] = dict(result)
        try:
            self.receipts.update(operation_id, late_restore=late)
        except (OSError, ValueError):
            bridge_logger.warning(
                "Reboot force: late hand-back not receipted | operation=%s agent=%s",
                operation_id,
                name,
            )

    def _merge_manifest_agent(
        self,
        operation_id: str,
        name: str,
        residual: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        """Write one Agent's late outcome into the manifest as it is now.

        Only this Agent's entry is touched.  A late hand-back used to rewrite
        the manifest from a copy read before it awaited its Worker, so an Agent
        that settled last put every other Agent's entry back to the state it had
        before — and the request another Agent could not get back disappeared.
        """
        path = self._resume_manifest_path(operation_id)
        if path is None:
            raise OSError("bridge home is unavailable")
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(manifest, dict)
            or manifest.get("operation_id") != operation_id
            or manifest.get("phase") != "stopped"
            or not isinstance(manifest.get("agents"), dict)
        ):
            raise ValueError("invalid force reboot recovery manifest")
        try:
            agents = self._manifest_agents(manifest)
        except TypeError as exc:
            raise ValueError("invalid force reboot recovery manifest entries") from exc
        if agents != manifest["agents"] or name not in agents:
            raise ValueError("invalid force reboot recovery manifest entries")
        del agents[name]
        leftover = {
            kind: [dict(item) for item in entries if isinstance(item, Mapping)]
            for kind, entries in (residual or {}).items()
            if isinstance(entries, (list, tuple))
        }
        if any(leftover.values()):
            # Work that could not be put back stays named, exactly as it is now
            # recorded: never dropped, never reported as restored.
            agents[name] = leftover
        if agents:
            self._write_resume_manifest(operation_id, agents, phase="stopped")
        else:
            # The manifest must be removed before its source records can go.
            path.unlink()
            self._discard_capture_files(operation_id)
        return agents

    def _update_resume_summary(
        self,
        operation_id: str,
        name: str,
        totals: Mapping[str, int],
        agents: Mapping[str, Mapping[str, Any]],
    ) -> None:
        """Keep the operation's resume summary equal to the manifest on disk.

        Confirmed restores add up across late hand-backs, and "unconfirmed" is
        counted from what is recorded now: an Agent that cannot get its work
        back must not be reported as if the operation had nothing left.
        """
        if not operation_id:
            return
        try:
            current = self.receipts.get(operation_id) or {}
        except (OSError, ValueError):
            current = {}
        previous = dict(current.get("resume") or {})
        summary = {
            "pending": int(previous.get("pending") or 0)
            + int(totals.get("pending") or 0),
            "delayed": int(previous.get("delayed") or 0)
            + int(totals.get("delayed") or 0),
            "turns": int(previous.get("turns") or 0) + int(totals.get("turns") or 0),
            "unconfirmed": _manifest_unconfirmed(agents),
        }
        try:
            self.receipts.update(operation_id, resume=summary)
        except (OSError, ValueError):
            bridge_logger.warning(
                "Reboot force: resume summary not updated | operation=%s agent=%s",
                operation_id,
                name,
            )

    def _settle_lock(self, operation_id: str) -> asyncio.Lock:
        """One lock per operation: its late hand-backs merge one at a time."""
        lock = self._settle_locks.get(operation_id)
        if lock is None:
            lock = asyncio.Lock()
            self._settle_locks[operation_id] = lock
        return lock

    def _settle_task_done(self, key: str, operation_id: str) -> None:
        self._settle_tasks.pop(key, None)
        prefix = f"{operation_id}|"
        if not any(name.startswith(prefix) for name in self._settle_tasks):
            # Every stop of this operation has settled: nothing else will merge.
            self._settle_locks.pop(operation_id, None)

    async def _disarm_captures(
        self,
        operation_id: str,
        names: Sequence[str],
        handles: Mapping[str, AgentRuntimeHandle],
    ) -> None:
        """Drop this operation's capture wherever it was left armed.

        Only a stop armed with this operation's id records into it, so a plain
        user ``/stop`` is never folded into a force recovery.
        """
        for name in dict.fromkeys(names):
            handle = handles.get(name)
            disarm = getattr(handle, "disarm_reboot_capture", None)
            if not callable(disarm):
                continue
            try:
                await disarm(operation_id)
            except Exception:
                bridge_logger.warning(
                    "Reboot force: capture disarm failed | operation=%s agent=%s",
                    operation_id,
                    name,
                )

    async def _hand_back_after_abort(
        self,
        operation_id: str,
        payloads: Mapping[str, Mapping[str, Any]],
        stop_targets: Sequence[str],
        handles: Mapping[str, AgentRuntimeHandle],
    ) -> None:
        """Give stopped work back to the instance that is still serving.

        ``payloads`` is what the stops wrote, recovered verbatim where it is
        complete and as far as it got where the stop died. A target with nothing
        readable is unknown, never empty: it stays named in the manifest instead
        of being dropped on the floor.
        """
        restored: dict[str, dict[str, list[dict[str, Any]]]] = {}
        # This operation is over: its record must not arm a later stop.
        await self._disarm_captures(operation_id, stop_targets, handles)
        for name in stop_targets:
            payload = payloads.get(name)
            unconfirmed = [
                dict(item) for item in (payload or {}).get("unconfirmed") or ()
            ]
            unknown = [dict(item) for item in (payload or {}).get("unknown") or ()]
            if payload is None:
                # Nothing readable: what this stop took is unknown, and that is
                # exactly what has to stay visible.
                unknown.append(
                    _unknown_entry(operation_id, name, "capture_incomplete")
                )
            restored[name] = {
                "pending": [dict(item) for item in (payload or {}).get("pending") or ()],
                "delayed": [dict(item) for item in (payload or {}).get("delayed") or ()],
                "interrupted": [
                    dict(item) for item in (payload or {}).get("interrupted") or ()
                ],
                "unconfirmed": unconfirmed,
                "unknown": unknown,
            }
        totals = await self._resume_agents(
            operation_id, restored, handles=handles, discard_when_done=False
        )
        if not totals.get("unconfirmed"):
            # Everything the stop took is provably back in the queue.
            self._discard_capture_files(operation_id)

    def latest(
        self,
        *,
        owner_id=None,
        actor_id=None,
        chat_id=None,
        thread_id=None,
        surface="telegram",
    ):
        if not actor_id or not chat_id:
            return None
        for record in reversed(self.receipts.records()):
            origin = record.get("origin", {})
            recorded_owner = str(origin.get("owner_id") or "")
            if not recorded_owner:
                legacy_actor = str(origin.get("actor_id") or "")
                if legacy_actor.isdigit():
                    recorded_owner = f"user:{legacy_actor}"
            if (
                (
                    owner_id is None
                    or recorded_owner == str(owner_id)
                )
                and
                str(origin.get("actor_id")) == str(actor_id)
                and str(origin.get("chat_id")) == str(chat_id)
                and origin.get("thread_id") == thread_id
                and origin.get("surface", "telegram") == surface
            ):
                if self.receipt_fault and record["status"] in ACTIVE:
                    record.update(status="unconfirmed", reason="storage")
                return record
        return None

    @staticmethod
    def _operation_projection(record, *, after_sequence: int = 0):
        if (
            isinstance(after_sequence, bool) or not isinstance(after_sequence, int)
        ):
            raise ValueError("after_sequence must be an integer")
        receipt_status = str(record.get("status") or "")
        terminal = receipt_status not in ACTIVE
        if receipt_status == "succeeded":
            status = "completed"
        elif receipt_status == "failed" and record.get("restored"):
            status = "rolled_back"
        elif terminal:
            status = "failed"
        else:
            status = receipt_status
        progress = [
            event
            for event in record.get("progress") or ()
            if int(event.get("sequence") or 0) > after_sequence
        ]
        latest_sequence = max(
            (int(event.get("sequence") or 0) for event in record.get("progress") or ()),
            default=0,
        )
        reason = str(record.get("reason") or "")
        if reason in {"target_busy", "target_became_busy", "idle_timeout"}:
            blocking_ids = record.get("busy_targets") or ()
        elif reason in {"activity_unavailable", "activity_became_unavailable"}:
            blocking_ids = record.get("activity_targets") or ()
        else:
            blocking_ids = ()
        raw_display_names = record.get("display_names") or {}
        display_names = raw_display_names if isinstance(raw_display_names, Mapping) else {}
        blocking_targets = [
            {
                "agent_id": agent_id,
                "display_name": str(display_names.get(agent_id) or agent_id),
            }
            for agent_id in dict.fromkeys(
                str(value) for value in blocking_ids if str(value)
            )
        ]
        presentation_ack = record.get("presentation_ack") or {}
        # The Remote catch-up runs after the reboot has answered. Its failure is
        # a real, user-visible degradation of the same operation, so it is
        # projected beside the outcome instead of staying inside the receipt.
        remote_restart = record.get("remote_restart")
        remote_view = None
        if isinstance(remote_restart, Mapping):
            remote_view = {
                key: remote_restart.get(key)
                for key in (
                    "status",
                    "reason",
                    "target_commit",
                    "running_commit",
                    "old_pid",
                    "new_pid",
                    "verified",
                    "requested_by",
                )
                if remote_restart.get(key) is not None
            }
            # The moment the catch-up was last proven alive. A reader measures
            # the promise against this clock, not against the reboot's own age:
            # an accepted retry starts a fresh round, and the warning may only
            # disappear once that round answers.
            clock = _remote_restart_clock(remote_restart)
            if clock > 0:
                remote_view["catch_up_at"] = clock
            if remote_view.get("status") == "pending" and remote_restart_pending_expired(
                remote_restart
            ):
                # The catch-up is queued but has not answered yet. Keep it
                # visible so the reader keeps observing; only a marker that
                # outlived its whole budget turns into an honest unconfirmed.
                # Time spent handing captured work back is not the restart's
                # own budget: the hand-back refreshes the promise, a started
                # catch-up is aged from its start, and once this verdict turns
                # terminal the catch-up will not run at all.
                remote_view.update(
                    status="unconfirmed",
                    reason="remote_restart_pending_expired",
                    verified=False,
                )
        warnings = list(record.get("warnings") or ())
        if remote_view and remote_view.get("status") in REMOTE_RESTART_PROBLEM_STATES:
            code = f"remote_restart_{remote_view['status']}"
            if remote_view.get("reason"):
                code = f"{code}:{remote_view['reason']}"
            if code not in warnings:
                warnings.append(code)
        return {
            "operation_id": record["id"],
            "action": "reboot",
            "mode": record["mode"],
            "status": status,
            "phase": record.get("phase"),
            "terminal": terminal,
            "shared_generation_id": (record.get("shared_replacement") or {}).get("generation_id"),
            "outcome": record.get("outcome"),
            "notice": operation_notice(record),
            "warnings": warnings,
            "remote": remote_view,
            "duration_seconds": record.get("duration_seconds"),
            "created_at": record.get("created_at"),
            "finished_at": record.get("finished_at"),
            "latest_sequence": latest_sequence,
            "progress": progress,
            "targets": list(record.get("targets") or ()),
            "source_agent": record.get("source_agent"),
            "start_message": dict((record.get("start_delivery") or {}).get("presentation_message") or {}),
            "lifecycle_state": record.get("lifecycle_state"),
            "reason": reason,
            "blocking_targets": blocking_targets,
            "presentation_ack": {
                "required": False,
                "status": presentation_ack.get("status") or "not_required",
                "expected_sequence": presentation_ack.get("expected_sequence"),
                "sequence": presentation_ack.get("sequence"),
            },
        }

    def visible_operations(self, *, owner_id: str):
        """Discover owner-scoped lifecycle changes, including Telegram origins."""
        result = []
        for record in reversed(self.receipts.records()):
            origin = record.get("origin") or {}
            recorded_owner = str(origin.get("owner_id") or "")
            if not recorded_owner and str(origin.get("actor_id") or "").isdigit():
                recorded_owner = "user:" + str(origin["actor_id"])
            if recorded_owner != str(owner_id or ""):
                continue
            # Existing sessions can recover a recent completion after disconnect.
            timestamps = [float(event.get("created_at") or 0) for event in record.get("progress") or ()]
            marker = record.get("remote_restart")
            if isinstance(marker, Mapping):
                # An operator retry moves only the catch-up marker. Without its
                # clock the receipt would drop out of discovery while the Remote
                # is still behind, and a page reload would lose the warning.
                try:
                    timestamps.append(_remote_restart_clock(marker))
                except (TypeError, ValueError):
                    pass
            if record.get("status") not in ACTIVE and max(timestamps, default=0) < time.time() - 60:
                continue
            result.append(self._operation_projection(record))
        return result

    @staticmethod
    def _receipt_owner(record: Mapping[str, Any]) -> str:
        """The owner a receipt belongs to, Telegram origins included."""

        origin = record.get("origin") or {}
        owner = str(origin.get("owner_id") or "")
        if not owner and str(origin.get("actor_id") or "").isdigit():
            owner = "user:" + str(origin["actor_id"])
        return owner

    def _latest_unsettled_remote(self, owner_id: str) -> Mapping[str, Any] | None:
        """The newest receipt whose Remote is not proven to be current.

        A queued promise counts: the operator must hear "already queued" rather
        than have a second restart stacked on the first.
        """

        owner = str(owner_id or "")
        if not owner:
            return None
        try:
            records = list(self.receipts.records())
        except Exception:
            return None
        for record in reversed(records):
            if not isinstance(record, Mapping):
                continue
            if self._receipt_owner(record) != owner:
                continue
            if str(record.get("mode") or "") not in BROAD_REBOOT_MODES:
                continue
            marker = record.get("remote_restart")
            status = str(marker.get("status") or "") if isinstance(marker, Mapping) else ""
            if status in REMOTE_RESTART_PROBLEM_STATES or status == "pending":
                return record
        return None

    async def request_remote_catch_up(
        self, *, owner_id: str, operation_id: str | None = None
    ) -> dict[str, Any]:
        """Operator-requested retry of the post-reboot Remote catch-up.

        A client cannot stop and start the Remote through the very gateway it is
        restarting: the stop succeeds, the gateway goes away, and the start is
        never delivered. The whole restart therefore runs here, in one action,
        through the same verified routine the automatic catch-up uses -- the OS
        supervisor replaces the process, so nothing depends on the caller's
        connection surviving -- and the outcome is written onto the receipt the
        operator is already reading. Nothing is restarted when the evidence does
        not support it; the caller gets a reason instead.
        """

        def refuse(reason: str, **extra: Any) -> dict[str, Any]:
            return {"status": "refused", "reason": reason, **extra}

        target = str(operation_id or "").strip()
        record: Mapping[str, Any] | None
        if target:
            try:
                stored = self.receipts.get(target)
            except Exception:
                stored = None
            if not isinstance(stored, Mapping) or self._receipt_owner(stored) != str(
                owner_id or ""
            ):
                return refuse("operation_not_found")
            record = stored
        else:
            record = self._latest_unsettled_remote(owner_id)
            if record is None:
                return refuse("nothing_to_catch_up")
        operation = str(record.get("id") or "")
        if not self._catch_up_admitted(record):
            return refuse("operation_not_settled", operation_id=operation)
        if not self._remote_catch_up_expected(record):
            return refuse("mode_does_not_restart_remote", operation_id=operation)
        if not self._remote_catch_up_current(record):
            # A later shared replacement has superseded this receipt. Its Remote
            # target commit belongs to a generation that is no longer running, so
            # retrying from it would restart a healthy Remote and then compare it
            # against the wrong commit.
            return refuse("operation_superseded", operation_id=operation)
        if self._remote_catch_up_settled(record):
            # Already proven caught up: nothing left to repair, and restarting
            # anyway would cut a Remote that is demonstrably on the right code.
            return refuse("nothing_to_catch_up", operation_id=operation)
        marker = record.get("remote_restart")
        if (
            isinstance(marker, Mapping)
            and str(marker.get("status") or "") == "pending"
            and not remote_restart_pending_expired(marker)
        ):
            # A catch-up is already queued: retrying it would cut the gateway a
            # second time for the same promise.
            return {
                "status": "pending",
                "reason": "already_queued",
                "operation_id": operation,
                "target_commit": marker.get("target_commit") or None,
            }
        pending = self._remote_restart_pending_marker(record)
        pending["requested_by"] = "operator"
        try:
            self.receipts.update(operation, remote_restart=pending)
        except (OSError, ValueError):
            self.receipt_fault = True
            bridge_logger.exception(
                "Operator Remote catch-up could not be promised: operation=%s",
                operation,
            )
            return refuse("receipt_not_writable", operation_id=operation)
        try:
            task = asyncio.create_task(self._apply_remote_restart(dict(record)))
        except RuntimeError:  # no running loop: nothing can be restarted here
            return refuse("event_loop_unavailable", operation_id=operation)
        self._remote_restart_tasks.add(task)
        task.add_done_callback(self._remote_restart_tasks.discard)
        return {
            "status": "pending",
            "operation_id": operation,
            "target_commit": pending.get("target_commit"),
        }

    def operation(
        self,
        operation_id: str,
        *,
        owner_id: str,
        agent_id: str,
        after_sequence: int = 0,
    ):
        """Return one owner/Agent-scoped monotonic PAO operation projection."""

        if (
            not isinstance(operation_id, str)
            or len(operation_id) != 32
            or any(char not in "0123456789abcdef" for char in operation_id)
        ):
            return None
        if isinstance(after_sequence, bool) or not isinstance(after_sequence, int):
            raise ValueError("after_sequence must be an integer")
        if after_sequence < 0:
            raise ValueError("after_sequence must be non-negative")
        owner = str(owner_id or "").strip()
        agent = str(agent_id or "").strip().casefold()
        if not owner or not agent:
            return None
        record = self.receipts.get(operation_id)
        if record is None:
            return None
        origin = record.get("origin") or {}
        recorded_owner = str(origin.get("owner_id") or "")
        if not recorded_owner:
            legacy_actor = str(origin.get("actor_id") or "")
            if legacy_actor.isdigit():
                recorded_owner = f"user:{legacy_actor}"
        if (
            recorded_owner != owner
            or str(record.get("source_agent") or "").casefold() != agent
        ):
            return None
        return self._operation_projection(record, after_sequence=after_sequence)

    def acknowledge_start_presentation(
        self,
        operation_id: str,
        *,
        owner_id: str,
        agent_id: str,
        sequence: int,
        message_id: str | None = None,
    ) -> dict[str, Any]:
        """Retain legacy browser-render observations without gating execution.

        Authentication supplies ``owner_id``; callers must not take it from
        the request body.  Scope mismatch is intentionally indistinguishable
        from a missing operation.
        """

        operation = self.operation(
            operation_id,
            owner_id=owner_id,
            agent_id=agent_id,
        )
        if operation is None:
            return {"acknowledged": False, "reason": "not_found"}
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence <= 0:
            return {"acknowledged": False, "reason": "invalid_sequence"}
        if message_id is not None and (
            not isinstance(message_id, str) or len(message_id) > 200
        ):
            return {"acknowledged": False, "reason": "invalid_message_id"}
        record = self.receipts.get(operation_id)
        notice = (record.get("start_delivery") or {}).get("presentation_message") or {}
        if notice.get("message_id") and message_id != notice["message_id"]:
            return {"acknowledged": False, "reason": "message_mismatch"}
        ack = dict(record.get("presentation_ack") or {})
        status = ack.get("status") or "not_required"
        if status == "not_required":
            return {"acknowledged": False, "reason": "not_required"}
        expected_sequence = ack.get("expected_sequence")
        if sequence != expected_sequence:
            return {"acknowledged": False, "reason": "sequence_mismatch"}
        if status == "confirmed":
            if ack.get("sequence") != sequence:
                return {"acknowledged": False, "reason": "sequence_mismatch"}
            return {
                "acknowledged": True,
                "duplicate": True,
                "operation": self._operation_projection(record),
            }
        if status == "expired" or record.get("status") not in ACTIVE:
            return {"acknowledged": False, "reason": "not_pending"}
        ack.update(
            status="confirmed",
            sequence=sequence,
            message_id=message_id,
            confirmed_at=time.time(),
        )
        record = self.receipts.update(
            operation_id,
            presentation_ack=ack,
        )
        return {
            "acknowledged": True,
            "duplicate": False,
            "operation": self._operation_projection(record),
        }

    async def _deliver(self, record, *, starting=False):
        origin = record.get("origin", {})
        surface = origin.get("surface", "telegram")
        delivery_key = "start_delivery" if starting else "delivery"
        if record[delivery_key]["status"] == "not_requested":
            return {"sent": False}
        if surface == "telegram" and not origin.get("chat_id"):
            return {"sent": False}
        rendered = {}

        def render(sender, display):
            text = render_notice(
                record,
                starting=starting,
                sender=sender,
                sender_display=display,
                surface=surface,
            )
            rendered["text"] = text
            return text

        idempotency_key = f"reboot:{record['id']}:{'starting' if starting else 'final'}"

        if origin.get("session_id"):
            from orchestrator.frontend_notice_delivery import deliver_notice

            return await deliver_notice(
                self.kernel, agent_id=record["source_agent"], origin=origin,
                text=render(record["source_agent"], None), publication_id=idempotency_key,
                send_notice=send_runtime_notice,
                recovery_category="transient" if starting else "command_result",
                recovery=int(record[delivery_key].get("attempts") or 0) > 1,
                original_at=record.get("created_at") if starting else record.get("finished_at"),
            )

        if surface == "telegram":
            result = await send_runtime_notice(
                self.kernel,
                source_agent=record["source_agent"],
                operation_id=record["id"],
                notice_kind="starting" if starting else "final",
                chat_id=origin["chat_id"],
                thread_id=origin.get("thread_id"),
                render_text=render,
            )
            if result.get("sent") and rendered.get("text"):
                message = runtime_session.record_kernel_presentation_notice(
                    self.kernel,
                    agent_id=record["source_agent"],
                    text=rendered["text"],
                    idempotency_key=idempotency_key,
                )
                if message and starting:
                    from orchestrator.frontend_projection import transport_text_component
                    result["presentation_message"] = {
                        "message_id": message.get("message_id"), "session_id": message.get("session_id"),
                        "text": transport_text_component(rendered["text"], "telegram-html")["text"],
                    }
            return result

        # Workbench (and other shared-primary frontends) are delivered through
        # the session store that survives Worker cutover; no Telegram send.
        text = render(record["source_agent"], None)
        message = runtime_session.record_kernel_presentation_notice(
            self.kernel,
            agent_id=record["source_agent"],
            text=text,
            idempotency_key=idempotency_key,
        )
        if message:
            from orchestrator.frontend_projection import transport_text_component
            return {
                "sent": True,
                "sender": "workbench",
                "message_id": message.get("message_id"),
                **({"presentation_message": {"message_id": message.get("message_id"), "session_id": message.get("session_id"),
                    "text": transport_text_component(text, "telegram-html")["text"]}} if starting else {}),
            }
        return {"sent": False}

    def _record_start_delivery(self, record, result):
        delivery = dict(record.get("start_delivery") or {})
        if delivery.get("status") == "not_requested":
            return record
        delivery["attempts"] = int(delivery.get("attempts") or 0) + 1
        if result.get("sent"):
            delivery.update(
                status="sent",
                sender=result.get("sender"),
                message_id=result.get("message_id"),
                sent_at=time.time(),
                presentation_message=result.get("presentation_message") or {},
            )
            return self.receipts.update(
                record["id"],
                phase="start_visible",
                start_delivery=delivery,
                progress_message_id=result.get("message_id"),
            )
        delivery.update(status="exhausted", next_attempt_at=0)
        return self.receipts.update(record["id"], start_delivery=delivery)

    def _fence_reboot_routes(self, record: Mapping[str, Any]) -> None:
        """Gate the frozen target set only after start progress is readable."""

        handles = self._target_handles(tuple(record.get("targets") or ()))
        broad = str(record.get("mode") or "") in BROAD_REBOOT_MODES
        for handle in handles.values():
            handle.fence_for_reboot(reject_new=broad)
        if broad:
            gateway = getattr(self.kernel, "api_gateway", None)
            if gateway is not None and hasattr(gateway, "_accepting_requests"):
                gateway._accepting_requests = False

    async def send_pending(self, *, now=None):
        if getattr(self.kernel, "_handoff_draining", False) or getattr(
            self.kernel, "is_stopping", False
        ):
            return
        async with self.delivery_lock:
            moment = time.time() if now is None else now
            for record in self.receipts.records():
                delivery = record["delivery"]
                if (
                    record["status"] in ACTIVE
                    or delivery["status"] != "pending"
                    or delivery["next_attempt_at"] > moment
                ):
                    continue
                origin = record.get("origin") or {}
                if origin.get("surface", "telegram") == "telegram":
                    runtimes = self.kernel._runtime_map()
                    if runtimes and not any(getattr(handle, "telegram_connected", False)
                                            for handle in runtimes.values()):
                        continue  # Keep the confirmation durable throughout an outage.
                if delivery["attempts"] >= MAX_DELIVERY_ATTEMPTS:
                    delivery["status"] = "exhausted"
                    self.receipts.update(record["id"], delivery=delivery)
                    continue
                # Reserve the attempt before transport I/O. A crash or failed
                # acknowledgement write must not reset the retry budget.
                delivery["attempts"] += 1
                delivery["next_attempt_at"] = moment + 5 * 3 ** (
                    delivery["attempts"] - 1
                )
                self.receipts.update(record["id"], delivery=delivery)
                try:
                    result = await self._deliver(record)
                except Exception as exc:
                    bridge_logger.warning(
                        "Reboot receipt delivery failed (%s)", type(exc).__name__
                    )
                    result = {"sent": False}
                if result.get("sent"):
                    delivery.update(
                        status="sent",
                        sender=result["sender"],
                        message_id=result["message_id"],
                        sent_at=moment,
                    )
                elif result.get("delivery_state") in {"expired", "suppressed"}:
                    # FC has intentionally closed this endpoint; stop the
                    # notice retry owner without claiming a successful send.
                    delivery.update(status="exhausted", next_attempt_at=0,
                                    reason="telegram_replay_" + result["delivery_state"])
                else:
                    delivery.update(
                        status=(
                            "exhausted"
                            if delivery["attempts"] >= MAX_DELIVERY_ATTEMPTS
                            else "pending"
                        ),
                        next_attempt_at=moment
                        + max(
                            result.get("retry_after", 5),
                            5 * 3 ** (delivery["attempts"] - 1),
                        ),
                    )
                self.receipts.update(record["id"], delivery=delivery)

    def _runtime_state_dir(self) -> Path:
        return instance_runtime_dir(self.kernel.paths.bridge_home)

    def _stage_shared_replacement(self, record: dict[str, Any]) -> dict[str, Any]:
        """Persist the whole-Function request before publishing it to Core."""

        request_id = record["id"]
        workers = {
            handle.name: {
                "old_pid": handle.worker_pid,
                "old_worker_nonce": str(
                    getattr(handle.client, "nonce", "")
                    or handle.metadata.get("worker_nonce")
                    or ""
                ),
                "old_worker_started_at": handle.metadata.get("worker_started_at"),
                "generation_id": handle.generation_id,
            }
            for handle in self.kernel.runtimes
            if handle.name in record["targets"]
        }
        shared = {
            "status": "requested",
            "request_id": request_id,
            "requested_at": time.time(),
            "old_shared_pid": os.getpid(),
            "generation_id": None,
        }
        self.receipts.update(
            record["id"],
            status="running",
            phase="shared_replacement_requested",
            lifecycle_state="accepted",
            workers=workers,
            shared_replacement=shared,
            **self._metrics_snapshot(record),
        )
        return shared

    def _publish_shared_replacement(self, shared: Mapping[str, Any]) -> None:
        request_id = str(shared.get("request_id") or "")
        if len(request_id) != 32 or any(
            char not in "0123456789abcdef" for char in request_id
        ):
            raise ValueError("invalid shared Function replacement request id")
        write_record(
            self._runtime_state_dir() / "kernel-requests" / f"{request_id}.json",
            {"id": request_id},
        )
        bridge_logger.info(
            "Whole-Function replacement submitted: operation=%s", request_id
        )

    async def _wait_for_workbench_control_release(
        self, record: Mapping[str, Any]
    ) -> None:
        """Let the initiating Workbench POST leave admission tracking."""

        origin = record.get("origin") or {}
        if str(origin.get("surface") or "") != "workbench":
            return
        outstanding = max(
            0, int(getattr(self.kernel, "_handoff_requests", 0) or 0)
        )
        if outstanding != 1:
            return
        request_idle = getattr(self.kernel, "_handoff_requests_idle", None)
        if request_idle is None:
            return
        try:
            await asyncio.wait_for(
                request_idle.wait(),
                timeout=WORKBENCH_CONTROL_RELEASE_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            bridge_logger.warning(
                "Workbench reboot control request did not release before "
                "shared handoff: operation=%s",
                record["id"],
            )

    async def _replacement_worker_evidence(
        self,
        handle: AgentRuntimeHandle,
        previous: Mapping[str, Any],
        *,
        expected_generation: str,
    ) -> dict[str, Any]:
        evidence = await self._online_evidence(
            handle.client,
            previous=previous,
            route_client=handle.client,
        )
        if (
            evidence.get("generation_id") != expected_generation
            or evidence.get("observed_generation_id") != expected_generation
        ):
            failed_checks = list(evidence.get("failed_checks") or ())
            if "generation_mismatch" not in failed_checks:
                failed_checks.append("generation_mismatch")
            evidence["failed_checks"] = failed_checks
            evidence["online"] = False
            evidence["state"] = "unavailable"
        return evidence

    def _remote_restart_target_commit(self, record: Mapping[str, Any]) -> str:
        """The commit the committed generation was actually built from."""

        from orchestrator.version_info import generation_provenance

        shared = record.get("shared_replacement") or {}
        provenance = generation_provenance(
            getattr(getattr(self.kernel, "paths", None), "bridge_home", None),
            str(shared.get("generation_id") or "") or None,
        ) or {}
        candidates = [provenance.get("commit")]
        candidates.extend(
            (worker or {}).get("source_commit")
            for worker in (record.get("workers") or {}).values()
            if isinstance(worker, Mapping)
        )
        for value in candidates:
            commit = str(value or "").strip().casefold()
            if commit:
                return commit
        return ""

    async def _restart_stale_remote(
        self, record: Mapping[str, Any], *, target_commit: str
    ) -> dict[str, Any]:
        """Restart the supervised Remote only when it is running stale code."""

        from orchestrator import remote_lifecycle
        from remote.runtime_identity import pid_is_alive, read_runtime_claim

        root = Path(str(getattr(getattr(self.kernel, "paths", None), "bridge_home", "") or ""))
        code_root = Path(
            str(getattr(getattr(self.kernel, "paths", None), "code_root", "") or root)
        )
        outcome: dict[str, Any] = {
            "status": "skipped",
            "reason": "",
            "target_commit": target_commit or None,
            "running_commit": None,
            "old_pid": None,
            "new_pid": None,
            "verified": False,
        }
        try:
            settings = remote_lifecycle.load_settings(root)
        except Exception as exc:
            outcome.update(
                reason="remote_settings_unavailable", error=type(exc).__name__
            )
            return outcome
        if not settings.enabled:
            outcome["reason"] = "remote_disabled_by_configuration"
            return outcome
        try:
            disabled = remote_lifecycle.read_disabled_state(root)
        except Exception as exc:
            outcome.update(
                reason="remote_disabled_state_unreadable", error=type(exc).__name__
            )
            return outcome
        if disabled is not None:
            outcome["reason"] = "remote_disabled_by_operator"
            return outcome

        claim = read_runtime_claim(root)
        if not isinstance(claim, Mapping):
            outcome["reason"] = "remote_not_running"
            return outcome
        try:
            old_pid = int(claim.get("pid") or 0)
        except (TypeError, ValueError):
            old_pid = 0
        if not old_pid or not pid_is_alive(old_pid):
            outcome.update(reason="remote_not_running", old_pid=old_pid or None)
            return outcome
        provenance = claim.get("provenance")
        running_commit = str(
            (provenance or {}).get("commit") if isinstance(provenance, Mapping) else ""
        ).strip().casefold()
        outcome.update(old_pid=old_pid, running_commit=running_commit or None)
        if not target_commit:
            # Without the adopted commit there is nothing to compare against;
            # restarting on a guess would interrupt a Remote that may be fine.
            outcome["reason"] = "target_commit_unknown"
            return outcome
        if running_commit and running_commit == target_commit:
            outcome["reason"] = "remote_current"
            return outcome

        try:
            control = await asyncio.wait_for(
                remote_lifecycle.control_remote_supervisor(
                    root, action="restart", code_root=code_root
                ),
                timeout=REMOTE_RESTART_AFTER_MAX_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            outcome.update(status="unconfirmed", reason="remote_restart_timeout")
            return outcome
        control = control if isinstance(control, Mapping) else {}
        outcome["control"] = {
            key: control.get(key)
            for key in ("ok", "action", "reason", "exit_code", "service_name")
            if control.get(key) is not None
        }

        deadline = time.monotonic() + REMOTE_RESTART_VERIFY_SECONDS
        claiming_target = False
        while True:
            refreshed = read_runtime_claim(root)
            refreshed = refreshed if isinstance(refreshed, Mapping) else {}
            try:
                new_pid = int(refreshed.get("pid") or 0)
            except (TypeError, ValueError):
                new_pid = 0
            new_provenance = refreshed.get("provenance")
            new_commit = str(
                (new_provenance or {}).get("commit")
                if isinstance(new_provenance, Mapping)
                else ""
            ).strip().casefold()
            try:
                claim_port = int(refreshed.get("port") or 0)
            except (TypeError, ValueError):
                claim_port = 0
            if new_pid and new_pid != old_pid and pid_is_alive(new_pid):
                outcome.update(new_pid=new_pid, running_commit=new_commit or None)
                if new_commit and new_commit != target_commit:
                    outcome.update(status="failed", reason="remote_commit_mismatch")
                    return outcome
                if new_commit == target_commit:
                    # The runtime claim is written before the HTTP service
                    # starts serving, and a Linux ``Type=simple`` supervisor
                    # returns while the child is still starting. Identity and
                    # commit are necessary; a live, ready ``/health`` from that
                    # very process is what makes the restart verified.
                    claiming_target = True
                    ready, health = await self._remote_health_ready(
                        settings,
                        pid=new_pid,
                        commit=target_commit,
                        port=claim_port,
                    )
                    if health:
                        outcome["health"] = health
                    if ready:
                        outcome.update(status="restarted", reason="", verified=True)
                        return outcome
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(REMOTE_RESTART_VERIFY_POLL_SECONDS)
        if claiming_target:
            # The process reports the adopted commit but never served a healthy
            # answer inside the budget: report it, never as verified.
            outcome.update(status="unconfirmed", reason="remote_health_unconfirmed")
            return outcome
        outcome.update(
            status="failed" if not control.get("ok") else "unconfirmed",
            reason=(
                "remote_restart_failed"
                if not control.get("ok")
                else "remote_restart_unverified"
            ),
        )
        return outcome

    async def _remote_health_ready(
        self, settings, *, pid: int, commit: str, port: int = 0
    ) -> tuple[bool, dict[str, Any]]:
        """Confirm the new process, the adopted commit and a ready ``/health``.

        A Remote whose configured port is taken serves on a stable fallback
        port and records the real one in its runtime claim, so the claim port
        is probed first; the configured port stays as a compatibility
        fallback.
        """

        from orchestrator import remote_lifecycle
        from remote.local_http import local_http_hosts

        detail: dict[str, Any] = {"ready": False, "reason": "health_unreachable"}
        candidates: list[int] = []
        try:
            claim_port = int(port or 0)
        except (TypeError, ValueError):
            claim_port = 0
        if claim_port > 0:
            candidates.append(claim_port)
        try:
            configured_port = int(getattr(settings, "port", 0) or 0)
        except (TypeError, ValueError):
            configured_port = 0
        if configured_port > 0 and configured_port not in candidates:
            candidates.append(configured_port)
        if not candidates:
            detail["reason"] = "health_port_unknown"
            return False, detail
        detail["ports"] = candidates
        targets = [
            (candidate, host)
            for candidate in candidates
            for host in local_http_hosts()
        ]
        use_tls = bool(getattr(settings, "use_tls", False))
        for port, host in targets:
            try:
                health = await remote_lifecycle.fetch_remote_health(
                    host, port, use_tls=use_tls
                )
            except Exception:
                health = None
            if not isinstance(health, Mapping):
                continue
            instance = health.get("instance")
            instance = instance if isinstance(instance, Mapping) else {}
            claim = instance.get("runtime_claim")
            claim = claim if isinstance(claim, Mapping) else {}
            try:
                reported_pid = int(claim.get("pid") or 0)
            except (TypeError, ValueError):
                reported_pid = 0
            provenance = claim.get("provenance")
            reported_commit = str(
                (provenance or {}).get("commit")
                if isinstance(provenance, Mapping)
                else ""
            ).strip().casefold()
            state = str(health.get("status") or "")
            detail.update(
                host=host,
                port=port,
                reported_pid=reported_pid or None,
                reported_commit=reported_commit or None,
                health_status=state or None,
            )
            if reported_pid != pid:
                # An unanswered identity claim is not our new process either.
                detail["reason"] = (
                    "health_pid_mismatch" if reported_pid else "health_identity_unknown"
                )
                continue
            if reported_commit and reported_commit != commit:
                detail["reason"] = "health_commit_mismatch"
                return False, detail
            if health.get("ok") is not True or state != "ready":
                detail["reason"] = "health_not_ready"
                continue
            detail.update(ready=True, reason="")
            return True, detail
        return False, detail

    @staticmethod
    def _catch_up_admitted(receipt: Mapping[str, Any] | None) -> bool:
        """A readable successful terminal receipt is the catch-up's admission."""

        if not isinstance(receipt, Mapping):
            return False
        return (
            str(receipt.get("status") or "") == "succeeded"
            and str(receipt.get("phase") or "") == "finished"
        )

    def _remote_catch_up_expected(self, record: Mapping[str, Any]) -> bool:
        """Only a broad reboot hands its Remote a new commit to follow."""

        return str(record.get("mode") or "") in BROAD_REBOOT_MODES

    def _remote_catch_up_current(self, record: Mapping[str, Any]) -> bool:
        """Whether this receipt still describes the generation that is running.

        A Remote target commit is only meaningful for the shared generation the
        receipt was adopted from. Once a later replacement committed, an older
        receipt points at a commit nothing is expected to adopt any more, so
        restarting from it would interrupt a Remote that is already correct.
        Unknown values on either side are not proof of supersession.
        """

        recorded = str(
            (record.get("shared_replacement") or {}).get("generation_id") or ""
        )
        current = str(getattr(self.kernel, "shared_generation_id", "") or "")
        if not recorded or not current:
            return True
        return recorded == current

    @staticmethod
    def _remote_catch_up_settled(record: Mapping[str, Any]) -> bool:
        """Whether the Remote is already proven to be on the adopted commit."""

        marker = record.get("remote_restart")
        if not isinstance(marker, Mapping):
            return False
        return (
            str(marker.get("status") or "") == "restarted"
            and marker.get("verified") is True
        )

    def _remote_restart_pending_marker(
        self, record: Mapping[str, Any]
    ) -> dict[str, Any]:
        """The catch-up promise, written together with the reboot's own answer."""

        return {
            "status": "pending",
            "target_commit": self._remote_restart_target_commit(record) or None,
            "verified": False,
            "queued_at": time.time(),
        }

    def _request_remote_restart(self, record: Mapping[str, Any]):
        """Queue the post-receipt Remote catch-up without blocking the reboot."""

        if not self._remote_catch_up_expected(record):
            return None
        operation_id = str(record.get("id") or "")
        # The restart cuts the gateway for a moment. It may only run on a
        # promise the operator can actually read: a catch-up nobody can see is
        # worse than a Remote that kept running, because the reboot would look
        # clean while the Remote stayed on the old code.
        try:
            stored = self.receipts.get(operation_id)
        except Exception:
            stored = None
        marker = stored.get("remote_restart") if isinstance(stored, Mapping) else None
        if not isinstance(marker, Mapping) or str(
            marker.get("status") or ""
        ) != "pending":
            bridge_logger.warning(
                "Remote catch-up skipped: no readable pending marker | operation=%s",
                operation_id,
            )
            return None
        if remote_restart_pending_expired(marker):
            # Every reader already sees this promise as terminal. Scheduling the
            # restart now would disconnect the Remote after the operation looks
            # settled and nobody is watching, so it is closed out instead.
            self._settle_expired_remote_restart(operation_id, marker)
            return None
        try:
            task = asyncio.create_task(self._apply_remote_restart(record))
        except RuntimeError:  # no running loop: nothing can be restarted here
            bridge_logger.warning(
                "Remote catch-up skipped: no event loop | operation=%s",
                record.get("id"),
            )
            return None
        self._remote_restart_tasks.add(task)
        task.add_done_callback(self._remote_restart_tasks.discard)
        return task

    def _settle_expired_remote_restart(
        self, operation_id: str, marker: Mapping[str, Any]
    ) -> None:
        """Close an expired promise exactly as every reader already sees it."""

        try:
            self.receipts.update(
                operation_id,
                remote_restart={
                    **dict(marker),
                    "status": "unconfirmed",
                    "reason": "remote_restart_pending_expired",
                    "verified": False,
                },
            )
        except (OSError, ValueError):
            self.receipt_fault = True
            bridge_logger.exception(
                "Expired Remote catch-up could not be closed out: operation=%s",
                operation_id,
            )
            return
        bridge_logger.warning(
            "Remote catch-up closed as unconfirmed: the promise expired before "
            "it started | operation=%s",
            operation_id,
        )

    async def _hold_remote_restart_promise(self, operation_id: str) -> None:
        """Keep a queued promise provably alive while captured work is handed back.

        The hand-back runs after the reboot's answer and before the restart, and
        it can outlast the promise's own age budget. Refreshing the marker keeps
        readers on ``pending`` — which is the truth, the Core is running and the
        catch-up is still queued — instead of letting them read a terminal
        ``unconfirmed`` for a catch-up that would then run anyway.

        The refresh itself is only honest while the promise is still within its
        budget: it resets the clock, so a heartbeat that lands after the deadline
        would re-open a promise every reader had already written off. Those are
        refused with the same verdict and the same time point the projection and
        the admission use; the marker then expires for good and is closed out by
        whichever admission reads it next.
        """

        started = time.monotonic()
        while (
            time.monotonic() - started
            < REMOTE_RESTART_HANDBACK_MAX_SECONDS
        ):
            await asyncio.sleep(REMOTE_RESTART_PENDING_HEARTBEAT_SECONDS)
            try:
                stored = self.receipts.get(operation_id)
            except Exception:
                return
            marker = (
                stored.get("remote_restart") if isinstance(stored, Mapping) else None
            )
            if not isinstance(marker, Mapping) or str(
                marker.get("status") or ""
            ) != "pending":
                # Settled, cancelled or never promised: nothing left to hold.
                return
            now = time.time()
            if remote_restart_pending_expired(marker, now=now):
                # A refresh that arrives after the deadline is not proof of
                # life: every reader already projects this promise as terminal
                # and has stopped observing. Writing the heartbeat anyway would
                # turn it back into a promise the admission honours, so the
                # restart would cut the gateway behind a client that had been
                # told the catch-up was never confirmed. The same time point and
                # the same rule decide here as the projection and the admission.
                bridge_logger.warning(
                    "Remote catch-up promise expired during the hand-back; a "
                    "late refresh is refused | operation=%s",
                    operation_id,
                )
                return
            try:
                self.receipts.update(
                    operation_id,
                    remote_restart={**dict(marker), "heartbeat_at": now},
                )
            except (OSError, ValueError):
                bridge_logger.warning(
                    "Remote catch-up promise could not be refreshed | operation=%s",
                    operation_id,
                )
                return

    async def _apply_remote_restart(self, record: Mapping[str, Any]) -> None:
        """Record the catch-up result; a failure here never rewrites the reboot."""

        operation_id = str(record.get("id") or "")
        if not operation_id:
            return
        try:
            # Read the durable receipt: the in-memory record handed to the
            # scheduler still carries the pre-commit shared replacement.
            latest = self.receipts.get(operation_id)
        except Exception:
            latest = None
        if not self._catch_up_admitted(latest):
            # Without a readable successful terminal state there is no proof
            # the reboot finished: restarting the Remote here could cut the
            # gateway off for a result nobody can recover.
            bridge_logger.warning(
                "Remote catch-up skipped: no durable success receipt | operation=%s",
                operation_id,
            )
            return
        promised = latest.get("remote_restart")
        if remote_restart_pending_expired(promised):
            # Last gate before the gateway is cut. If the promise already reads
            # as terminal, a reader has stopped observing and the restart must
            # not happen behind it: close the marker out instead of restarting.
            self._settle_expired_remote_restart(operation_id, promised)
            return
        try:
            # Handing captured work back can take a while. The promise made
            # with the reboot answers for the restart itself, so its clock
            # starts here instead of counting the hand-back against it.
            self.receipts.update(
                operation_id,
                remote_restart={
                    **dict(promised or {}),
                    "started_at": time.time(),
                },
            )
        except (OSError, ValueError):
            bridge_logger.warning(
                "Remote catch-up start could not be recorded | operation=%s",
                operation_id,
            )
        try:
            outcome = await self._restart_stale_remote(
                latest, target_commit=self._remote_restart_target_commit(latest)
            )
        except asyncio.CancelledError:
            outcome = {"status": "unconfirmed", "reason": "remote_restart_cancelled"}
        except Exception as exc:
            bridge_logger.exception(
                "Remote catch-up restart failed: operation=%s", operation_id
            )
            outcome = {
                "status": "failed",
                "reason": "remote_restart_error",
                "error": type(exc).__name__,
            }
        if outcome.get("status") == "restarted":
            main_logger.info(
                "Remote restarted after /reboot max: operation=%s pid=%s commit=%s",
                operation_id,
                outcome.get("new_pid"),
                str(outcome.get("target_commit") or "")[:12],
            )
        elif outcome.get("status") != "skipped":
            main_logger.warning(
                "Remote catch-up did not complete: operation=%s status=%s reason=%s",
                operation_id,
                outcome.get("status"),
                outcome.get("reason"),
            )
        if isinstance(promised, Mapping):
            carried = {}
            # Carry the provenance into the result: a reader must be able to
            # tell an operator-requested restart from the automatic one, and a
            # refusal leaves no marker at all, so this is also the difference
            # between "the instance accepted it" and "the instance said no".
            if promised.get("requested_by"):
                carried["requested_by"] = promised.get("requested_by")
            for key in ("queued_at", "started_at"):
                if promised.get(key):
                    carried[key] = promised.get(key)
            if carried:
                # The settlement refreshes the same clock the visibility window
                # reads. Replacing the marker wholesale used to drop it, so a
                # receipt an operator had just retried fell out of discovery the
                # moment it finally resolved, and the warning it left on screen
                # could never clear.
                carried["heartbeat_at"] = time.time()
                outcome = {**outcome, **carried}
        try:
            self.receipts.update(operation_id, remote_restart=outcome)
        except (OSError, ValueError):
            self.receipt_fault = True
            bridge_logger.exception(
                "Remote catch-up result could not be persisted: operation=%s",
                operation_id,
            )

    async def reconcile_shared_replacements(self, *, now: float | None = None) -> None:
        """Complete broad reboot receipts from the successor shared process."""

        if getattr(self.kernel, "_handoff_draining", False) or getattr(
            self.kernel, "is_stopping", False
        ):
            return
        state_dir = self._runtime_state_dir()
        self._promote_legacy_shared_replacements(state_dir)
        for record in self.receipts.records():
            shared = record.get("shared_replacement") or {}
            if (
                record.get("status") not in ACTIVE
                or shared.get("status") != "requested"
            ):
                continue
            if record.get("recovered") and not getattr(
                self.kernel, "_shared_replacement_continuity", False
            ):
                # A normal cold/recovery startup may observe the same committed
                # generation and online Workers after the previous Core died.
                # That is not continuity of the original hot transaction. Only
                # the shared process prepared by the live Core handoff may
                # confirm an inherited broad reboot receipt.
                await self._release_reboot_fences(record)
                interrupted = {
                    **shared,
                    "status": "unconfirmed",
                }
                self._finish(
                    record,
                    "unconfirmed",
                    reason="interrupted",
                    shared_replacement=interrupted,
                )
                continue
            request_id = str(shared.get("request_id") or "")
            receipt_path = state_dir / f"replacement-{request_id}.json"
            if not receipt_path.exists():
                # Core owns preparation/activation budgets and its result receipt.
                # A second wall-clock timer must not invent a failed transaction.
                continue
            try:
                if receipt_path.stat().st_size > 4096:
                    raise ValueError("oversized shared replacement receipt")
                replacement = json.loads(receipt_path.read_text(encoding="utf-8"))
                if (
                    not isinstance(replacement, dict)
                    or type(replacement.get("ok")) is not bool
                ):
                    raise ValueError("invalid shared replacement receipt")
            except (OSError, ValueError, TypeError) as exc:
                await self._release_reboot_fences(record)
                failed = {**shared, "status": "unconfirmed"}
                self._finish(
                    record,
                    "unconfirmed",
                    reason="shared_replacement_unconfirmed",
                    shared_replacement=failed,
                )
                bridge_logger.error(
                    "Shared replacement receipt is invalid: operation=%s error=%s",
                    request_id,
                    exc,
                )
                continue
            generation_id = str(replacement.get("generation_id") or "")
            if not replacement["ok"]:
                await self._release_reboot_fences(record)
                rolled_back = {
                    **shared,
                    "status": "rolled_back",
                    "generation_id": generation_id or None,
                }
                self._finish(
                    record,
                    "failed",
                    lifecycle_state="rolled_back",
                    restored=True,
                    reason="shared_replacement_failed",
                    shared_replacement=rolled_back,
                )
                continue
            current_generation = str(
                getattr(self.kernel, "shared_generation_id", "") or ""
            )
            if not generation_id or generation_id != current_generation:
                await self._release_reboot_fences(record)
                unconfirmed = {
                    **shared,
                    "status": "unconfirmed",
                    "generation_id": generation_id or None,
                }
                self._finish(
                    record,
                    "unconfirmed",
                    committed=True,
                    reason="shared_generation_mismatch",
                    shared_replacement=unconfirmed,
                )
                continue

            startup = dict(getattr(self.kernel, "startup_status", {}) or {})
            # Local service readiness and Worker identity determine lifecycle
            # completion. External connector recovery remains a health warning.
            shared_ready = (
                startup.get("services_ready", startup.get("ready")) is True
                and not startup.get("failed_agents", 0)
                and not any(issue.get("severity") in {"error", "critical"}
                            for issue in startup.get("issues") or ())
            )
            connector_warnings = ["connectors_unavailable"] if (
                startup.get("degraded")
                or getattr(self.kernel, "_connector_activation_pending", False)
            ) else []

            shared_result = {
                **shared,
                "status": "committed",
                "generation_id": generation_id,
                "adoption": dict(
                    getattr(self.kernel, "function_release_adoption", None) or {}
                ),
            }
            self.receipts.update(
                record["id"],
                phase="verifying",
                lifecycle_state="committed",
                committed=True,
                shared_replacement=shared_result,
            )
            handles = self.kernel._runtime_map()
            missing = [name for name in record["targets"] if name not in handles]
            evidence = {}
            metrics = self._metrics_for(record)
            qualification_stats = dict(
                getattr(
                    self.kernel.function_workers,
                    "last_qualification_stats",
                    {},
                )
                or {}
            )
            materialization_stats = dict(
                getattr(
                    self.kernel.function_workers,
                    "last_materialization_stats",
                    {},
                )
                or {}
            )
            qualification_stage = (
                "generation_cache_lookup"
                if qualification_stats.get("source")
                in {"memory_cache", "disk_cache"}
                else "qualification"
            )
            metrics["stage_timings_ms"][qualification_stage] = float(
                qualification_stats.get("duration_ms", 0.0)
            )
            metrics["stage_timings_ms"]["materialization"] = float(
                materialization_stats.get("duration_ms", 0.0)
            )
            candidate_timings = dict(
                getattr(
                    self.kernel.function_workers,
                    "candidate_prepare_timings_ms",
                    {},
                )
                or {}
            )
            metrics["stage_timings_ms"]["candidate_start"] = max(
                (float(candidate_timings.get(name, 0.0)) for name in record["targets"]),
                default=0.0,
            )
            metrics["work_counts"]["candidate_worker_count"] = len(
                record["targets"]
            )
            metrics["work_counts"]["manifest_hash_count"] = (
                int(qualification_stats.get("manifest_hash_count", 0))
                + int(materialization_stats.get("manifest_hash_count", 0))
                + len(record["targets"])
            )
            metrics["work_counts"]["full_closure_import_count"] = int(
                qualification_stats.get("full_closure_import_count", 0)
            )
            observation_started = time.perf_counter()
            try:
                if not missing:
                    evidence = dict(
                        zip(
                            record["targets"],
                            await asyncio.gather(
                                *(
                                    self._replacement_worker_evidence(
                                        handles[name],
                                        record.get("workers", {}).get(name, {}),
                                        expected_generation=generation_id,
                                    )
                                    for name in record["targets"]
                                )
                            ),
                            strict=True,
                        )
                    )
            except Exception:
                bridge_logger.exception(
                    "Replacement Worker evidence failed: operation=%s",
                    request_id,
                )
                missing = list(record["targets"])
            for name in record["targets"]:
                if name not in evidence:
                    evidence[name] = {
                        "state": "unconfirmed",
                        "failed_checks": ["status_read_failed"],
                        "observation_confidence": "unconfirmed",
                        "online": False,
                    }
            self._record_stage(record, "final_observation", observation_started)
            online = {
                name: bool(evidence[name].get("online"))
                for name in record["targets"]
            }
            confirmed = all(
                evidence[name].get("observation_confidence") == "confirmed"
                for name in record["targets"]
            )
            online_count = sum(online.values())
            if shared_ready and online_count == len(record["targets"]):
                catch_up_expected = self._remote_catch_up_expected(record)
                completion = {
                    "lifecycle_state": "online",
                    "outcome": "succeeded_with_warning" if connector_warnings else "succeeded",
                    "warnings": connector_warnings,
                    "observation_confidence": "confirmed",
                    "committed": True,
                    "reason": "",
                    "online": online,
                    "workers": evidence,
                    "generations": {name: generation_id for name in record["targets"]},
                    "shared_replacement": shared_result,
                }
                if catch_up_expected:
                    # The catch-up is promised inside the reboot's own answer.
                    # Handing work back below can take a while, and a reader that
                    # saw a finished reboot with no Remote state would stop
                    # observing before the Remote ever answered.
                    completion["remote_restart"] = self._remote_restart_pending_marker(
                        record
                    )
                persisted = self._finish(record, "succeeded", **completion)
                promise_holder = None
                try:
                    if record.get("resume_manifest"):
                        # Handing the captured work back can outlast the
                        # promise's age budget, and a reader that saw a terminal
                        # unconfirmed would stop observing while the catch-up was
                        # still coming. Keep the promise demonstrably alive for
                        # exactly as long as this hand-back runs.
                        if persisted and catch_up_expected:
                            promise_holder = asyncio.create_task(
                                self._hold_remote_restart_promise(str(record["id"]))
                            )
                        # The new generation is live; only now can the captured
                        # work be handed back without blocking the handoff.
                        await self.resume_restored_work(record)
                finally:
                    if promise_holder is not None:
                        promise_holder.cancel()
                        await asyncio.gather(promise_holder, return_exceptions=True)
                    # The receipt above is the reboot's answer. Only after it is
                    # durable does the supervised Remote catch up to the code the
                    # reboot adopted; that result is recorded on its own and never
                    # rewrites this outcome. A terminal write that did not land
                    # leaves nothing readable to verify against, so no restart is
                    # scheduled: the Remote keeps running rather than following a
                    # reboot whose result nobody can read back.
                    if persisted and catch_up_expected:
                        self._request_remote_restart(record)
                    elif not persisted:
                        bridge_logger.warning(
                            "Remote catch-up not scheduled: completion receipt is not "
                            "durable | operation=%s",
                            record.get("id"),
                        )
            else:
                outcome = "partial" if online_count else "failed"
                self._finish(
                    record,
                    "unconfirmed",
                    committed=True,
                    lifecycle_state=("committed" if online_count else "unconfirmed"),
                    outcome=outcome,
                    observation_confidence="confirmed" if confirmed else "unconfirmed",
                    reason="shared_services_unready" if not shared_ready else "readiness",
                    online=online,
                    workers=evidence,
                    shared_replacement=shared_result,
                )
                if record.get("resume_manifest"):
                    bridge_logger.warning(
                        "Reboot force: work not handed back, kept on disk | "
                        "operation=%s path=%s",
                        record.get("id"),
                        record.get("resume_manifest"),
                    )

    def _promote_legacy_shared_replacements(self, state_dir: Path) -> None:
        """Adopt a legacy broad receipt only after Core committed its handoff."""

        current_generation = str(
            getattr(self.kernel, "shared_generation_id", "") or ""
        )
        for marker_path, marker in legacy_handoff_markers(
            self.kernel.paths.bridge_home
        ):
            operation_id = marker["operation_id"]
            record = self.receipts.get(operation_id)
            if record is None:
                continue
            shared = record.get("shared_replacement") or {}
            if (
                record.get("mode") not in BROAD_REBOOT_MODES | {"same"}
                or record.get("status") != "succeeded"
                or shared.get("status") != "not_requested"
                or marker.get("old_shared_pid") == os.getpid()
            ):
                continue
            replacement_path = state_dir / f"replacement-{operation_id}.json"
            if not replacement_path.exists():
                continue
            try:
                if replacement_path.stat().st_size > 4096:
                    raise ValueError("oversized shared replacement receipt")
                replacement = json.loads(
                    replacement_path.read_text(encoding="utf-8")
                )
                if (
                    not isinstance(replacement, dict)
                    or replacement.get("ok") is not True
                    or replacement.get("generation_id") != current_generation
                ):
                    continue
                targets = list(record.get("targets") or ())
                workers = record.get("workers") or {}
                generations = record.get("generations") or {}
                worker_generation = str(marker.get("expected_generation_id") or "")
                if (
                    not targets
                    or min(targets) != marker.get("leader_agent")
                    or any(
                        generations.get(name) != worker_generation for name in targets
                    )
                ):
                    raise ValueError("legacy broad receipt generation mismatch")
                baselines = {}
                for name in targets:
                    evidence = workers.get(name) or {}
                    pid = evidence.get("new_pid")
                    if (
                        isinstance(pid, bool)
                        or not isinstance(pid, int)
                        or pid <= 0
                        or evidence.get("generation_id") != worker_generation
                        or evidence.get("online") is not True
                    ):
                        raise ValueError("legacy broad receipt evidence mismatch")
                    baselines[name] = {
                        "old_pid": pid,
                        # The legacy PID is the pre-handoff baseline. The
                        # successor Worker must run from the committed full
                        # shared generation, not the legacy Agent-only closure.
                        "generation_id": current_generation,
                    }
                leader = baselines.get(str(marker.get("leader_agent"))) or {}
                if leader.get("old_pid") != marker.get("worker_pid"):
                    raise ValueError("legacy bridge leader evidence mismatch")
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
                bridge_logger.error(
                    "Legacy broad reboot promotion rejected: operation=%s error=%s",
                    operation_id,
                    exc,
                )
                continue

            promoted = {
                "status": "requested",
                "request_id": operation_id,
                "requested_at": marker["requested_at"],
                "old_shared_pid": marker["old_shared_pid"],
                "generation_id": None,
            }
            self.receipts.update(
                operation_id,
                status="running",
                phase="shared_replacement_requested",
                lifecycle_state="accepted",
                committed=False,
                reason="",
                workers=baselines,
                shared_replacement=promoted,
            )
            try:
                marker_path.unlink()
            except OSError:
                bridge_logger.warning(
                    "Legacy reboot marker cleanup failed: operation=%s",
                    operation_id,
                )
            bridge_logger.info(
                "Legacy broad reboot receipt promoted after Core handoff: operation=%s",
                operation_id,
            )

    def start_delivery(self):
        if self.delivery_task is not None and not self.delivery_task.done():
            return
        try:
            self.receipts.recover()
        except (OSError, ValueError):
            self.receipt_fault = True
            bridge_logger.exception(
                "Reboot receipt recovery unavailable; new reboots will be rejected"
            )
            return

        async def watch():
            while True:
                try:
                    await self.reconcile_shared_replacements()
                    await self.send_pending()
                except Exception as exc:
                    bridge_logger.error(
                        "Reboot receipt watcher failed (%s)", type(exc).__name__
                    )
                try:
                    await asyncio.wait_for(self._delivery_wake.wait(), timeout=5)
                except TimeoutError:
                    pass
                self._delivery_wake.clear()

        self.delivery_task = asyncio.create_task(watch(), name="reboot-receipts")

    async def stop_delivery(self):
        if self.delivery_task:
            self.delivery_task.cancel()
            await asyncio.gather(self.delivery_task, return_exceptions=True)
            self.delivery_task = None

    def _finish(self, record, status, **fields):
        finished_at = time.time()
        duration_seconds = round(
            max(0.0, finished_at - float(record.get("created_at") or finished_at)),
            1,
        )
        lifecycle_state = fields.pop("lifecycle_state", None)
        warnings = list(dict.fromkeys(fields.get("warnings") or ()))
        fields["warnings"] = warnings
        outcome = fields.pop("outcome", None)
        if outcome is None:
            if status == "succeeded":
                outcome = "succeeded_with_warning" if warnings else "succeeded"
            elif status == "rejected":
                outcome = "rejected"
            elif status == "failed" and fields.get("restored"):
                outcome = "rolled_back"
            elif status == "unconfirmed" and any(
                bool(value) for value in (fields.get("online") or {}).values()
            ):
                outcome = "partial"
            else:
                outcome = "failed"
        observation_confidence = fields.pop("observation_confidence", None)
        if observation_confidence is None:
            observation_confidence = (
                "unconfirmed" if status == "unconfirmed" else "confirmed"
            )
        metrics = self._metrics_snapshot(record)
        fields.setdefault("stage_timings_ms", metrics["stage_timings_ms"])
        fields.setdefault("work_counts", metrics["work_counts"])
        if lifecycle_state is None:
            if status == "succeeded":
                lifecycle_state = "online"
            elif status == "failed" and fields.get("restored"):
                lifecycle_state = "rolled_back"
            elif status == "rejected" and fields.get("reason") == "candidate_rejected":
                lifecycle_state = "candidate_rejected"
            elif status == "rejected":
                lifecycle_state = "rejected"
            else:
                lifecycle_state = "unconfirmed"
        persisted = False
        try:
            self.receipts.update(
                record["id"],
                status=status,
                phase="finished",
                lifecycle_state=lifecycle_state,
                outcome=outcome,
                observation_confidence=observation_confidence,
                finished_at=finished_at,
                duration_seconds=duration_seconds,
                **fields,
            )
            bridge_logger.info(
                "Reboot result: operation=%s status=%s reason=%s",
                record["id"],
                status,
                fields.get("reason", ""),
            )
            persisted = True
        except (OSError, ValueError):
            self.receipt_fault = True
            bridge_logger.exception(
                "Reboot result could not be persisted; no final notice will be sent"
            )
        # Callers gate follow-up work on this answer: anything scheduled after a
        # lost terminal write would act on a reboot nobody can read back.
        return persisted

    @staticmethod
    async def _online_evidence(
        client,
        *,
        old_client=None,
        previous: Mapping[str, Any] | None = None,
        route_client=None,
    ):
        generation = getattr(client, "generation", None)
        receipt = getattr(generation, "receipt", None)
        expected_runtime = str(
            getattr(getattr(receipt, "runtime", None), "runtime_id", "") or ""
        )
        source_commit = str(getattr(receipt, "source_commit", "") or "")
        prior = dict(previous or {})
        old_pid = getattr(old_client, "pid", prior.get("old_pid"))
        new_pid = getattr(client, "pid", None)
        expected_nonce = str(
            getattr(client, "nonce", "")
            or getattr(client, "metadata", {}).get("worker_nonce")
            or ""
        )
        old_nonce = str(
            getattr(old_client, "nonce", "")
            or prior.get("old_worker_nonce")
            or ""
        )
        old_started_at = (
            getattr(old_client, "metadata", {}).get("worker_started_at")
            if old_client is not None
            else prior.get("old_worker_started_at")
        )
        process_alive = bool(client.process.is_alive())
        old_exited = (
            not old_client.process.is_alive() if old_client is not None else None
        )
        worker_identity_changed = not old_nonce or expected_nonce != old_nonce
        evidence = {
            "old_pid": old_pid,
            "new_pid": new_pid,
            "observed_pid": None,
            "pid_changed": old_pid is None or new_pid != old_pid,
            "old_exited": old_exited,
            "old_worker_nonce": old_nonce or None,
            "expected_worker_nonce": expected_nonce or None,
            "observed_worker_nonce": None,
            "worker_identity_changed": worker_identity_changed,
            "old_worker_started_at": old_started_at,
            "worker_started_at": None,
            "worker_adopted_at": None,
            "generation_id": str(getattr(client, "generation_id", "") or ""),
            "observed_generation_id": None,
            "source_commit": source_commit or None,
            "runtime_id": expected_runtime or None,
            "observed_runtime_id": None,
            "observed_agent": None,
            "agent_matches": False,
            "process_alive": process_alive,
            "active": False,
            "accepting": False,
            "backend_ready": False,
            "startup_success": False,
            "state": "unavailable",
            "failed_checks": [],
            "observation_confidence": "confirmed",
            "online": False,
        }
        if not process_alive:
            evidence["failed_checks"] = ["candidate_exited"]
            return evidence
        try:
            metadata = await client.call("worker.metadata", timeout=10)
            evidence.update(
                observed_pid=metadata.get("worker_pid"),
                observed_worker_nonce=metadata.get("worker_nonce"),
                worker_started_at=metadata.get("worker_started_at"),
                worker_adopted_at=metadata.get("worker_adopted_at"),
                observed_generation_id=metadata.get("generation_id"),
                observed_runtime_id=metadata.get("runtime_id"),
                observed_agent=metadata.get("name"),
                agent_matches=metadata.get("name") == client.agent_name,
                active=metadata.get("worker_phase") == "ACTIVE",
                accepting=bool(metadata.get("worker_accepting")),
                backend_ready=bool(metadata.get("backend_ready")),
                startup_success=bool(metadata.get("startup_success")),
            )
            failed_checks = []
            if (
                not evidence["agent_matches"]
                or evidence["observed_pid"] != new_pid
                or not expected_nonce
                or evidence["observed_worker_nonce"] != expected_nonce
                or not worker_identity_changed
            ):
                failed_checks.append("identity_mismatch")
            if evidence["observed_generation_id"] != evidence["generation_id"]:
                failed_checks.append("generation_mismatch")
            if expected_runtime and evidence["observed_runtime_id"] != expected_runtime:
                failed_checks.append("runtime_mismatch")
            if not evidence["active"] or not evidence["accepting"]:
                failed_checks.append("route_not_accepting")
            if not evidence["backend_ready"]:
                failed_checks.append("backend_not_ready")
            if not evidence["startup_success"]:
                failed_checks.append("startup_failed")
            if route_client is not None and route_client is not client:
                failed_checks.append("old_route_not_retired")
            evidence["failed_checks"] = list(dict.fromkeys(failed_checks))
            evidence["online"] = not evidence["failed_checks"]
            evidence["state"] = "online_new" if evidence["online"] else "unavailable"
        except Exception as exc:
            evidence["failed_checks"] = ["status_read_failed"]
            evidence["state"] = "unconfirmed"
            evidence["observation_confidence"] = "unconfirmed"
            evidence["status_error"] = type(exc).__name__
        return evidence

    @staticmethod
    async def _online(client):
        evidence = await RebootManager._online_evidence(client)
        return bool(evidence["online"])

    def reload_project_modules(self, module_names=None):
        del module_names
        raise FunctionWorkerError(
            "In-process module reload is retired; /reboot replaces qualified Function processes"
        )

    def _target_handles(
        self,
        names: tuple[str, ...],
    ) -> dict[str, AgentRuntimeHandle]:
        runtime_map = self.kernel._runtime_map()
        missing = [name for name in names if name not in runtime_map]
        if missing:
            raise ValueError(f"reboot target is not running: {missing}")
        handles = {name: runtime_map[name] for name in names}
        invalid = [
            name
            for name, handle in handles.items()
            if not isinstance(handle, AgentRuntimeHandle)
        ]
        if invalid:
            raise ValueError(
                f"reboot targets are not isolated Function Workers: {invalid}"
            )
        return handles

    async def _observe_target_activity(
        self,
        selected_targets: tuple[str, ...],
        handles: Mapping[str, AgentRuntimeHandle],
    ) -> tuple[dict[str, tuple[bool, int, int]], list[str]]:
        """Read the owning Workers, not asynchronously updated route caches.

        This is an observation, not an idle reservation: the transactional
        route fence and drain still handle work arriving after this check.
        """

        observations = await asyncio.gather(
            *(
                handles[name].client.call("worker.metadata", timeout=10)
                for name in selected_targets
            ),
            return_exceptions=True,
        )
        unavailable_targets: list[str] = []
        activity_by_target: dict[str, tuple[bool, int, int]] = {}
        for name, state in zip(selected_targets, observations, strict=True):
            if (
                not isinstance(state, dict)
                or type(state.get("is_generating")) is not bool
                or type(state.get("queue_depth")) is not int
                or state["queue_depth"] < 0
            ):
                unavailable_targets.append(name)
                continue
            detached = state.get("detached_request_count")
            activity_by_target[name] = (
                state["is_generating"],
                state["queue_depth"],
                detached if type(detached) is int and detached > 0 else 0,
            )
        return activity_by_target, unavailable_targets

    async def _preflight_target_activity(
        self,
        selected_targets: tuple[str, ...],
        handles: Mapping[str, AgentRuntimeHandle],
        record: Mapping[str, Any],
        *,
        busy_reason: str = "target_busy",
        unavailable_reason: str = "activity_unavailable",
    ) -> bool:
        """Reject a reboot before cutover when live Worker work cannot drain."""

        started = time.perf_counter()
        activity_by_target, unavailable_targets = await self._observe_target_activity(
            selected_targets, handles
        )
        busy_targets = [
            name
            for name, (generating, queue_depth, _detached) in activity_by_target.items()
            if generating or queue_depth
        ]

        self._record_stage(record, "activity_preflight", started)

        if unavailable_targets:
            for name in unavailable_targets:
                bridge_logger.warning(
                    "Reboot activity unavailable: target=%s", name
                )
            self._finish(
                record,
                "rejected",
                reason=unavailable_reason,
                activity_targets=unavailable_targets,
            )
            return False
        if busy_targets:
            for name in busy_targets:
                generating, queue_depth, _detached = activity_by_target[name]
                bridge_logger.info(
                    "Reboot target busy: target=%s generating=%s queued=%s",
                    name,
                    generating,
                    queue_depth,
                )
            self._finish(
                record,
                "rejected",
                reason=busy_reason,
                busy_targets=busy_targets,
            )
            return False
        return True

    async def _release_reboot_fences(self, record: Mapping[str, Any]) -> None:
        runtime_map = self.kernel._runtime_map()
        await asyncio.gather(
            *(
                runtime_map[name].release_reboot_fence()
                for name in record.get("targets", ())
                if name in runtime_map
            )
        )
        if record.get("mode") in BROAD_REBOOT_MODES and not getattr(
            self.kernel, "_handoff_draining", False
        ):
            gateway = getattr(self.kernel, "api_gateway", None)
            if gateway is not None and hasattr(gateway, "_accepting_requests"):
                gateway._accepting_requests = True

    async def _prepare_candidates(
        self,
        targets: tuple[str, ...],
        *,
        record: Mapping[str, Any] | None = None,
    ) -> tuple[dict[str, FunctionWorkerClient], dict[str, str]]:
        qualification_started = time.perf_counter()
        qualified_generation = getattr(
            self.kernel.function_workers, "qualified_generation", None
        )
        if callable(qualified_generation):
            generation = await qualified_generation()
        else:
            generation = await asyncio.to_thread(
                self.kernel.function_workers.qualify_generation
            )
        if record is not None:
            qualification_stats = dict(
                getattr(
                    self.kernel.function_workers,
                    "last_qualification_stats",
                    {},
                )
                or {}
            )
            source = qualification_stats.get("source")
            stage = (
                "generation_cache_lookup"
                if source in {"memory_cache", "disk_cache"}
                else "qualification"
            )
            self._record_stage(record, stage, qualification_started)
            counts = self._metrics_for(record)["work_counts"]
            counts["manifest_hash_count"] = int(
                qualification_stats.get("manifest_hash_count", 0)
            )
            counts["full_closure_import_count"] = int(
                qualification_stats.get("full_closure_import_count", 0)
            )
        self.kernel.function_workers.remember_generation(generation)
        prepare_generation = getattr(
            self.kernel.function_workers,
            "prepare_generation",
            None,
        )
        materialization_started = time.perf_counter()
        if callable(prepare_generation):
            generation, generation_root = await prepare_generation(
                generation,
                source_already_verified=True,
            )
        else:
            generation_root = None
        if record is not None:
            self._record_stage(record, "materialization", materialization_started)
            materialization_stats = dict(
                getattr(
                    self.kernel.function_workers,
                    "last_materialization_stats",
                    {},
                )
                or {}
            )
            counts = self._metrics_for(record)["work_counts"]
            counts["manifest_hash_count"] = int(
                counts.get("manifest_hash_count", 0)
            ) + int(materialization_stats.get("manifest_hash_count", 0))
        bridge_logger.info(
            "Function generation verified before cutover: generation=%s "
            "modules=%s probe_pid=%s runtime=%s",
            generation.manifest.generation_id,
            len(generation.manifest.entries),
            generation.receipt.probe_pid,
            generation.receipt.runtime.runtime_id,
        )

        def _prepare(name: str):
            if generation_root is None:
                return self.kernel.function_workers.prepare_worker(name, generation)
            return self.kernel.function_workers.prepare_worker(
                name,
                generation,
                generation_root=generation_root,
            )

        tasks = {
            name: asyncio.create_task(
                _prepare(name),
                name=f"prepare-function-worker:{name}",
            )
            for name in targets
        }
        candidate_started = time.perf_counter()
        try:
            results = await asyncio.gather(*tasks.values(), return_exceptions=True)
        except asyncio.CancelledError:
            results = await asyncio.gather(*tasks.values(), return_exceptions=True)
            await asyncio.gather(
                *(
                    result.shutdown(force=True)
                    for result in results
                    if not isinstance(result, BaseException)
                ),
                return_exceptions=True,
            )
            raise
        candidates: dict[str, FunctionWorkerClient] = {}
        failed: dict[str, str] = {}
        for name, result in zip(tasks, results, strict=True):
            if isinstance(result, BaseException):
                failed[name] = f"prepare: {type(result).__name__}: {result}"
            else:
                candidates[name] = result
        if failed:
            # A per-Agent candidate failure is local: it is reported in the
            # receipt while every healthy target still upgrades.
            bridge_logger.error(
                "Function Worker candidates failed to prepare: %s",
                "; ".join(f"{name}: {reason}" for name, reason in failed.items()),
            )
        if record is not None:
            self._record_stage(record, "candidate_start", candidate_started)
            counts = self._metrics_for(record)["work_counts"]
            counts["candidate_worker_count"] = len(candidates)
            # Worker admission rechecks only the nonce-bound generation
            # receipt. It does not read or hash the artifact again.
            counts["manifest_hash_count"] = int(
                counts.get("manifest_hash_count", 0)
            )
        return candidates, failed

    @staticmethod
    async def _resume_old_workers(
        handles: Mapping[str, AgentRuntimeHandle],
        old_clients: Mapping[str, FunctionWorkerClient],
        quiesced: set[str],
    ) -> dict[str, bool]:
        async def resume(name: str) -> None:
            client = old_clients[name]
            if client.process.is_alive():
                try:
                    state = await client.call("worker.metadata", timeout=10)
                    if name in quiesced or state.get("worker_phase") in {
                        "QUIESCED",
                        "DRAINING",
                    }:
                        await client.call("worker.resume", timeout=30.0)
                except Exception as exc:
                    bridge_logger.error(
                        "Previous Worker could not resume for %s: %s",
                        name,
                        exc,
                    )
            await handles[name].abort_cutover()

        await asyncio.gather(
            *(resume(name) for name in old_clients),
            return_exceptions=True,
        )
        states = await asyncio.gather(
            *(RebootManager._online(client) for client in old_clients.values())
        )
        return dict(zip(old_clients, states, strict=True))

    def _publish_generation_state(self) -> None:
        self.kernel.function_workers.publish_generation_state()

    async def hot_restart(self, restart: Mapping[str, Any]) -> bool:
        try:
            record = self.receipts.get(
                restart.get("operation_id")
            ) or self._new_receipt(restart)
        except (OSError, ValueError):
            bridge_logger.exception(
                "Reboot rejected before execution: receipt storage unavailable"
            )
            return False
        if record["status"] not in ACTIVE:
            return record["status"] == "succeeded"
        self.active_operation = record["id"]
        self._metrics_for(record)
        staged_shared = None
        result = False
        try:
            record = self.receipts.update(
                record["id"], status="running", phase="announcing"
            )
            notice_started = time.perf_counter()
            try:
                async with asyncio.timeout(REBOOT_START_NOTICE_TIMEOUT_SECONDS):
                    start_result = await self._deliver(record, starting=True)
            except Exception as exc:
                bridge_logger.warning(
                    "Reboot start notification failed (%s)", type(exc).__name__
                )
                start_result = {"sent": False}
            record = self._record_start_delivery(record, start_result)
            self._record_stage(record, "start_notice", notice_started)
            self.receipts.update(record["id"], phase="preparing")
            if str(restart.get("mode") or "same") in BROAD_REBOOT_MODES:
                selected_targets = tuple(record["targets"])
                try:
                    handles = self._target_handles(selected_targets)
                except ValueError as exc:
                    bridge_logger.error(
                        "Shared Function reboot scope rejected: %s", exc
                    )
                    self._finish(record, "rejected", reason="invalid_scope")
                    result = False
                else:
                    idle = await self._preflight_target_activity(
                        selected_targets, handles, record
                    )
                    if idle:
                        staged_shared = self._stage_shared_replacement(record)
                        result = True
            else:
                result = await self._perform_restart(restart, record)
                if result:
                    await self.resume_restored_work(restart)
        except asyncio.CancelledError:
            current = self.receipts.get(record["id"])
            if current["status"] in ACTIVE:
                self._finish(record, "unconfirmed", reason="interrupted")
            raise
        except Exception:
            self._finish(record, "unconfirmed", reason="unexpected")
            bridge_logger.exception("Reboot result could not be confirmed")
            result = False
        finally:
            self.active_operation = None
            if staged_shared is not None:
                try:
                    await self._wait_for_workbench_control_release(record)
                    self._publish_shared_replacement(staged_shared)
                except Exception:
                    await self._release_reboot_fences(record)
                    failed = {**staged_shared, "status": "unconfirmed"}
                    self._finish(
                        record,
                        "unconfirmed",
                        reason="shared_replacement_unconfirmed",
                        shared_replacement=failed,
                    )
                    bridge_logger.exception(
                        "Whole-Function replacement request could not be published"
                    )
                    result = False
            else:
                await self._release_reboot_fences(record)
            # The independent watcher owns retry I/O. A backlog must not keep
            # the lifecycle loop inside this reboot or delay the next command.
            enqueue_started = time.perf_counter()
            self._delivery_wake.set()
            self._record_stage(record, "notification_enqueue", enqueue_started)
            try:
                self.receipts.update(record["id"], **self._metrics_snapshot(record))
            except (OSError, ValueError):
                self.receipt_fault = True
                bridge_logger.exception("Reboot timing receipt could not be persisted")
            self._operation_metrics.pop(record["id"], None)
        return result

    async def _hand_back_stopped_work(self, restart, record) -> None:
        """After a failed cutover, return stopped work to the instance still serving."""
        raw = restart.get("resume_manifest") or record.get("resume_manifest")
        if not raw:
            return
        try:
            await self.resume_restored_work(
                {
                    **restart,
                    "operation_id": str(
                        record.get("id") or restart.get("operation_id") or ""
                    ),
                    "resume_manifest": raw,
                }
            )
        except Exception:
            bridge_logger.warning(
                "Reboot force: stopped work could not be handed back | operation=%s",
                record.get("id"),
            )

    def _commit_receipt(self, active, handles, old_clients, kept) -> dict[str, Any]:
        """The committed-route facts exactly as the receipt reports them."""
        return {
            "committed": True,
            "generations": {
                name: handles[name].generation_id for name in active
            },
            "workers": {
                name: {
                    "old_pid": old_clients[name].pid,
                    "new_pid": handles[name].worker_pid,
                    "generation_id": handles[name].generation_id,
                    "source_commit": str(
                        getattr(
                            getattr(handles[name].client.generation, "receipt", None),
                            "source_commit",
                            "",
                        )
                        or ""
                    )
                    or None,
                }
                for name in active
            },
            "kept": kept,
        }

    @staticmethod
    def _routes_are_committed(handles, candidates, active) -> bool:
        """True once the live routes already point at the new Workers."""
        return bool(active) and all(
            handles[name].client is candidates[name] for name in active
        )

    async def _shutdown_unadopted_candidates(
        self, candidates, activation, kept
    ) -> dict[str, str]:
        """Dispose only the candidates that never took a route."""
        cleanup_failures: dict[str, str] = {}
        for name, candidate in list(candidates.items()):
            if name in activation:
                continue
            try:
                await candidate.shutdown(force=True)
            except Exception as exc:
                reason = f"cleanup: {type(exc).__name__}: {exc}"
                cleanup_failures[name] = reason
                recorded = str(kept.get(name, ""))
                if reason not in recorded:
                    kept[name] = f"{recorded}; {reason}" if recorded else reason
                main_logger.warning(
                    "Candidate Worker cleanup failed for %s: %s", name, exc
                )
                bridge_logger.warning(
                    "Candidate Worker cleanup failed for %s: %s", name, exc
                )
        return cleanup_failures

    def _dispose_unadopted_candidates(self, candidates, activation, kept) -> None:
        """Teardown that must not hold a cancelled reboot on a hung shutdown."""
        if not any(name not in activation for name in candidates):
            return
        task = asyncio.create_task(
            self._shutdown_unadopted_candidates(candidates, activation, kept),
            name="reboot-candidate-cleanup",
        )
        pending = getattr(self, "_candidate_cleanup_tasks", None)
        if pending is None:
            pending = self._candidate_cleanup_tasks = set()
        pending.add(task)
        task.add_done_callback(pending.discard)

    async def _complete_committed_cutover(
        self, active, activation, warnings: list[str]
    ) -> None:
        """Publish what the committed routes serve and hand connectors over.

        Shared by the uninterrupted path and by a cancellation that lands after
        the route exchange. A committed cutover must leave the recovery snapshot
        on the generation the routes actually serve; skipping it would make the
        next crash recovery start from a stale artifact reference, and the
        connectors would never be granted the committed Workers.
        """
        try:
            self._publish_generation_state()
        except Exception as exc:
            warnings.append("generation_state_publish_failed")
            main_logger.exception(
                "Function Worker generation state publication failed after commit: %s",
                exc,
            )
            bridge_logger.exception(
                "Function Worker generation state publication failed after commit: %s",
                exc,
            )
        try:
            self.kernel.function_workers.schedule_topology()
        except Exception:
            warnings.append("topology_publish_failed")
            bridge_logger.exception("Topology notification failed after reboot commit")
        try:
            # Connector recovery follows the committed route as a separate,
            # non-blocking lifecycle action. Topology publication remains pure.
            activate_committed = getattr(
                self.kernel.function_workers,
                "activate_committed_connectors",
                None,
            )
            activate_workers = getattr(
                self.kernel.function_workers,
                "activate_worker_connectors",
                None,
            )
            if callable(activate_committed):
                await activate_committed(
                    active,
                    refresh_configuration=True,
                )
            elif callable(activate_workers):
                activate_workers(active)
        except Exception:
            warnings.append("connector_activation_deferred")
            bridge_logger.exception(
                "Worker connector activation was deferred after reboot commit"
            )
        if any(
            bool(activation[name].get("telegram_bot_fingerprint"))
            and not bool(activation[name].get("telegram_connected"))
            for name in active
        ):
            warnings.append("connectors_unavailable")

    def _own_committed_finish(self, work) -> asyncio.Task:
        """Run the post-commit tail on a task of its own.

        A committed cutover still owes the recovery snapshot, the connector
        hand-over and the retirement of the swapped-in Workers. A caller
        cancellation can land inside the connector hand-over, so those steps get
        an execution path that outlives the caller instead of dying with it.
        """
        task = asyncio.ensure_future(work)
        pending = getattr(self, "_committed_finish_tasks", None)
        if pending is None:
            pending = self._committed_finish_tasks = set()
        pending.add(task)

        def _settled(done) -> None:
            pending.discard(done)
            if done.cancelled():
                return
            error = done.exception()
            if error is not None:
                bridge_logger.error(
                    "Committed reboot cutover tail failed: %s", error
                )

        task.add_done_callback(_settled)
        return task

    async def _settle_committed_reboot(self, work, warnings: list[str]):
        """Await the committed tail without letting the caller cancel it."""
        task = self._own_committed_finish(work)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # The routes are committed: the tail keeps finishing on its own
            # task, so the connector hand-over and the retirement still happen.
            if "cutover_interrupted_after_commit" not in warnings:
                warnings.append("cutover_interrupted_after_commit")
            bridge_logger.warning(
                "Reboot cancelled while finishing a committed cutover; "
                "connector hand-over and Worker retirement continue"
            )
            raise

    async def drain_committed_finishes(
        self,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Settle every committed cutover tail before this process exits.

        The tail owns its own task so a caller cancellation cannot drop it, but
        a host that closes the event loop cancels it anyway: the recovery
        snapshot keeps the new generation while the connector hand-over and the
        Worker retirement never happen. The exit path awaits the tail here,
        while the loop and IPC are still up, and reports what it could not
        settle instead of pretending the cutover completed.
        """
        timeout = COMMITTED_FINISH_DRAIN_TIMEOUT_SECONDS if timeout is None else min(
            timeout, COMMITTED_FINISH_DRAIN_TIMEOUT_SECONDS
        )
        pending = tuple(getattr(self, "_committed_finish_tasks", ()) or ())
        if not pending:
            return {"pending": 0, "finished": 0, "timed_out": False}
        done, still = await asyncio.wait(pending, timeout=timeout)
        if still:
            bridge_logger.error(
                "Committed cutover tail did not finish before exit: %s pending",
                len(still),
            )
            return {"pending": len(still), "finished": len(done), "timed_out": True}
        bridge_logger.info(
            "Committed cutover tail settled before exit: %s task(s)", len(done)
        )
        return {"pending": 0, "finished": len(done), "timed_out": False}

    async def _observe_committed_workers(self, active, handles, old_clients):
        return dict(
            zip(
                active,
                await asyncio.gather(
                    *(
                        self._online_evidence(
                            handles[name].client,
                            old_client=old_clients[name],
                            route_client=handles[name].client,
                        )
                        for name in active
                    )
                ),
                strict=True,
            )
        )

    async def _finish_committed_reboot(
        self,
        record,
        active,
        handles,
        old_clients,
        activation,
        kept,
        committed: dict[str, Any],
        warnings: list[str],
        *,
        cleanup_failures: dict[str, str] | None = None,
        interrupted: bool = False,
        mode: str = "",
        selected_targets: tuple[str, ...] = (),
    ) -> bool:
        """Everything a committed cutover still owes, in execution order.

        Shared by the uninterrupted path and by a cancellation that lands after
        the route exchange, so the two can never drift apart again.
        """
        await self._complete_committed_cutover(active, activation, warnings)
        if cleanup_failures:
            warnings.append("candidate_cleanup_failed")
        if kept:
            warnings.append("targets_kept")
        if interrupted:
            # Observe before the bounded teardown is scheduled, so the receipt
            # reports the state the cancellation interrupted.
            evidence = await self._observe_committed_workers(
                active, handles, old_clients
            )
            self.kernel.function_workers.retire_workers(
                [old_clients[name] for name in active]
            )
        else:
            worker_summary = ", ".join(
                f"{name}=pid:{handles[name].worker_pid}"
                f"/{handles[name].generation_id[7:19]}"
                for name in active
            )
            main_logger.info(
                "Function Worker reboot complete: mode=%s targets=%s %s",
                mode,
                selected_targets,
                worker_summary,
            )
            bridge_logger.info(
                "Function Worker reboot committed: mode=%s targets=%s %s",
                mode,
                selected_targets,
                worker_summary,
            )
            print(
                "\033[38;5;108m  ✓ reboot complete — "
                f"{len(active)} isolated Worker(s) switched"
                + (f", kept: {sorted(kept)}" if kept else "")
                + "\033[0m\n",
                flush=True,
            )
            # All old routes are fenced and every old Worker is QUIESCED. Their
            # bounded teardown is owned by the supervisor, outside readiness.
            self.kernel.function_workers.retire_workers(
                [old_clients[name] for name in active]
            )
            evidence = await self._observe_committed_workers(
                active, handles, old_clients
            )
        states = {name: bool(item["online"]) for name, item in evidence.items()}
        if not interrupted:
            self._record_stage(record, "final_observation", time.perf_counter())
        if any(item.get("old_exited") is False for item in evidence.values()):
            warnings.append("old_worker_exit_pending")
        warnings = list(dict.fromkeys(warnings))
        online = all(states.values())
        committed["workers"] = evidence
        if interrupted:
            if not online:
                warnings.append("targets_unconfirmed")
            self._finish(
                record,
                "succeeded" if online else "unconfirmed",
                lifecycle_state="online" if online else "committed",
                outcome="succeeded_with_warning" if online else "partial",
                warnings=warnings,
                online=states,
                **committed,
            )
            return online
        observation_confidence = (
            "confirmed"
            if all(
                item.get("observation_confidence") == "confirmed"
                for item in evidence.values()
            )
            else "unconfirmed"
        )
        online_count = sum(states.values())
        if online_count == len(states):
            legacy_status = "succeeded"
            lifecycle_state = "online"
            outcome = "succeeded_with_warning" if warnings else "succeeded"
        elif online_count:
            legacy_status = "unconfirmed"
            lifecycle_state = "committed"
            outcome = "partial"
        else:
            legacy_status = "unconfirmed"
            lifecycle_state = "unconfirmed"
            outcome = "failed"
        self._finish(
            record,
            legacy_status,
            lifecycle_state=lifecycle_state,
            outcome=outcome,
            observation_confidence=observation_confidence,
            warnings=warnings,
            online=states,
            **committed,
            reason="" if online_count == len(states) else "readiness",
        )
        return True

    async def _perform_restart(self, restart, record) -> bool:
        mode = str(restart.get("mode") or "same")
        try:
            selected_targets = tuple(record["targets"])
            if not selected_targets:
                raise ValueError("reboot selected no running agents")
            handles = self._target_handles(selected_targets)
        except ValueError as exc:
            main_logger.error("Function Worker reboot scope rejected: %s", exc)
            bridge_logger.error("Function Worker reboot scope rejected: %s", exc)
            print(
                "\033[38;5;203m  ✗ reboot rejected — invalid target scope; "
                "no Worker was touched\033[0m\n",
                flush=True,
            )
            self._finish(record, "rejected", reason="invalid_scope")
            return False

        if not await self._preflight_target_activity(
            selected_targets, handles, record
        ):
            return False

        try:
            candidates, kept = await self._prepare_candidates(
                selected_targets,
                record=record,
            )
        except Exception as exc:
            main_logger.error("Function Worker generation rejected: %s", exc)
            bridge_logger.error(
                "Function Worker generation rejected before cutover: %s", exc
            )
            print(
                "\033[38;5;203m  ✗ reboot rejected — candidate Workers "
                "failed verification; active Workers were not touched\033[0m\n",
                flush=True,
            )
            self._finish(
                record,
                "rejected",
                lifecycle_state="candidate_rejected",
                reason=(
                    "source_update_incomplete"
                    if isinstance(exc, UncommittedFunctionSourceError)
                    else "candidate_rejected"
                ),
            )
            await self._hand_back_stopped_work(restart, record)
            return False

        if not candidates:
            main_logger.error(
                "Function Worker reboot prepared no candidates: %s", kept
            )
            bridge_logger.error(
                "Function Worker reboot prepared no candidates: %s", kept
            )
            self._finish(
                record,
                "rejected",
                lifecycle_state="candidate_rejected",
                reason="candidate_rejected",
                kept=kept,
            )
            await self._hand_back_stopped_work(restart, record)
            return False

        if not await self._preflight_target_activity(
            selected_targets,
            handles,
            record,
            busy_reason="target_became_busy",
            unavailable_reason="activity_became_unavailable",
        ):
            await asyncio.gather(
                *(candidate.shutdown(force=True) for candidate in candidates.values()),
                return_exceptions=True,
            )
            await self._hand_back_stopped_work(restart, record)
            return False

        old_clients: dict[str, FunctionWorkerClient] = {}
        quiesced: set[str] = set()
        active: list[str] = [
            name for name in selected_targets if name in candidates
        ]
        failure_reason = "route_busy"
        cutover_started = time.perf_counter()
        # The route-pointer exchange below is the transaction commit point.
        # Anything after it is reported as a committed cutover, never rolled
        # back, even when the reboot task is cancelled while disposing leftovers.
        route_committed = False
        try:
            self._fence_reboot_routes(record)
            self.receipts.update(record["id"], phase="switching")
            for name in list(active):
                try:
                    old_clients[name] = await asyncio.wait_for(
                        handles[name].begin_cutover(),
                        timeout=REBOOT_DRAIN_TIMEOUT_SECONDS,
                    )
                except Exception as exc:
                    kept[name] = f"cutover: {type(exc).__name__}: {exc}"
                    active.remove(name)

            failure_reason = "drain_failed"
            drain_results = await asyncio.gather(
                *(
                    old_clients[name].call(
                        "worker.quiesce",
                        {"timeout": REBOOT_DRAIN_TIMEOUT_SECONDS},
                        timeout=REBOOT_DRAIN_TIMEOUT_SECONDS + 10.0,
                    )
                    for name in active
                ),
                return_exceptions=True,
            )
            drain_failures: dict[str, str] = {}
            for name, result in zip(active, drain_results, strict=True):
                if isinstance(result, BaseException):
                    drain_failures[name] = f"drain: {type(result).__name__}: {result}"
                else:
                    quiesced.add(name)
            for name, reason in drain_failures.items():
                kept[name] = reason
                active.remove(name)
            if not drain_failures:
                # Every remaining target was still waiting on its route fence.
                failure_reason = "route_busy"
            if not active:
                raise FunctionWorkerError(
                    "old Worker drain failed: "
                    + "; ".join(
                        f"{name}: {reason}" for name, reason in kept.items()
                    )
                )
            for name in drain_failures:
                # Each left-behind Agent returns to service on its own Worker.
                await self._resume_old_workers(
                    {name: handles[name]}, {name: old_clients[name]}, set()
                )

            # The source and Core contract are checked after every old Worker
            # is quiescent and immediately before candidates can receive work.
            failure_reason = "source_changed"
            generation = next(iter(candidates.values())).generation
            verify = getattr(
                generation,
                "verify_qualification_seal",
                getattr(generation, "verify_qualified_source", generation.verify),
            )
            await asyncio.to_thread(verify, self.kernel.runtime_fingerprint)

            failure_reason = "activation_failed"
            activation_results = await asyncio.gather(
                *(
                    self.kernel.function_workers.activate_new_worker(candidates[name])
                    for name in active
                ),
                return_exceptions=True,
            )
            activation: dict[str, dict[str, Any]] = {}
            activation_failures: dict[str, str] = {}
            for name, result in zip(active, activation_results, strict=True):
                if isinstance(result, BaseException):
                    activation_failures[name] = (
                        f"activate: {type(result).__name__}: {result}"
                    )
                else:
                    activation[name] = dict(result)
            for name, reason in activation_failures.items():
                kept[name] = reason
                active.remove(name)
            if not active:
                raise FunctionWorkerError(
                    "candidate Worker activation failed: "
                    + "; ".join(
                        f"{name}: {reason}" for name, reason in kept.items()
                    )
                )
            for name in activation_failures:
                # The Agent keeps its current Worker; only it is left behind.
                await self._resume_old_workers(
                    {name: handles[name]}, {name: old_clients[name]}, set()
                )

            await self.kernel.function_workers.commit_handles_atomically(
                {
                    handles[name]: (candidates[name], activation[name])
                    for name in active
                }
            )
            route_committed = True
            self._record_stage(record, "cutover", cutover_started)
            # Routes now belong to `active`. A leftover candidate that refuses
            # to go away is reported on its own disposition; it must never drag
            # the committed routes into the rollback branch below.
            cleanup_failures = await self._shutdown_unadopted_candidates(
                candidates, activation, kept
            )
        except (Exception, asyncio.CancelledError) as exc:
            self._record_stage(record, "cutover", cutover_started)
            if route_committed or self._routes_are_committed(
                handles, candidates, active
            ):
                # Routes already point at the new Workers, so this cutover is
                # committed. A late failure or a cancellation (for example while
                # a leftover candidate is being disposed) must never shut down a
                # Worker that owns a route, and must never be reported as a
                # rollback. Record what the current routes actually serve.
                main_logger.warning(
                    "Function Worker cutover interrupted after commit: %s", exc
                )
                bridge_logger.warning(
                    "Function Worker cutover interrupted after commit: %s", exc
                )
                committed = self._commit_receipt(active, handles, old_clients, kept)
                try:
                    self.receipts.update(
                        record["id"],
                        phase="committed",
                        lifecycle_state="committed",
                        **committed,
                    )
                except (OSError, ValueError):
                    bridge_logger.exception(
                        "Reboot commit receipt write failed after interruption"
                    )
                # A cancelled teardown must not block on the hung call that was
                # interrupted; leftover candidates are disposed in the background.
                self._dispose_unadopted_candidates(candidates, activation, kept)
                warnings = ["cutover_interrupted_after_commit"]
                # The routes are committed, so the cancelled cutover still owes
                # the recovery snapshot, the connector hand-over and the
                # retirement of the swapped-in Workers. That tail runs on its own
                # task, so a cancellation inside the hand-over cannot drop it.
                online = await self._settle_committed_reboot(
                    self._finish_committed_reboot(
                        record,
                        active,
                        handles,
                        old_clients,
                        activation,
                        kept,
                        committed,
                        warnings,
                        interrupted=True,
                    ),
                    warnings,
                )
                if isinstance(exc, asyncio.CancelledError):
                    raise
                return online
            main_logger.error("Function Worker cutover rolled back: %s", exc)
            bridge_logger.error("Function Worker cutover rolled back: %s", exc)
            await asyncio.gather(
                *(candidate.shutdown(force=True) for candidate in candidates.values()),
                return_exceptions=True,
            )
            restored_states = await self._resume_old_workers(
                handles, old_clients, quiesced
            )
            untouched = {
                name: await self._online(handle.client)
                for name, handle in handles.items()
                if name not in old_clients
            }
            restored_states.update(untouched)
            restored = bool(restored_states) and all(restored_states.values())
            self._finish(
                record,
                "failed",
                lifecycle_state="rolled_back" if restored else "unconfirmed",
                restored=restored,
                online=restored_states,
                reason=failure_reason,
                kept=kept,
            )
            if restored:
                # The previous generation serves again, so give its stopped work
                # back instead of leaving it only on disk.
                await self._hand_back_stopped_work(restart, record)
            print(
                "\033[38;5;203m  ✗ reboot failed — candidate Workers were "
                f"discarded; previous Workers restored={restored}\033[0m\n",
                flush=True,
            )
            if isinstance(exc, asyncio.CancelledError):
                raise
            return False

        committed = self._commit_receipt(active, handles, old_clients, kept)
        try:
            self.receipts.update(
                record["id"],
                phase="committed",
                lifecycle_state="committed",
                **committed,
            )
        except (OSError, ValueError):
            # Routes have changed. Continue retirement/readiness; this is never
            # a reason to destroy the new Workers or claim a rollback.
            bridge_logger.exception("Reboot commit receipt write failed")

        # The route-pointer exchange above is the transaction commit point.
        # Publication cannot turn a completed commit into a false rollback
        # after active handles already reference the new Workers.
        warnings: list[str] = []
        await self._settle_committed_reboot(
            self._finish_committed_reboot(
                record,
                active,
                handles,
                old_clients,
                activation,
                kept,
                committed,
                warnings,
                cleanup_failures=cleanup_failures,
                mode=mode,
                selected_targets=selected_targets,
            ),
            warnings,
        )
        return True
# HASHI-Fingerprint: hfp_deb15dd9a31148b8b6fe122cb48e95bd
