import asyncio
import inspect
import json
import logging
import time
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from orchestrator import runtime_pending, scheduler_recovery, ui_language
from orchestrator.agent_stop_fence import AgentStopFenceStore, stop_fence_path
from orchestrator.background_jobs import NONTERMINAL_STATES
from orchestrator.config_json import (
    ConfigDocument,
    new_config_json,
    read_config_json,
    write_config_json,
)
from orchestrator.her_v2.request_policy import build_scheduler_request_context
from orchestrator.job_ownership import ownership_mismatch_label
from orchestrator.runtime_common import _safe_excerpt
from orchestrator.superloop_scheduler import advance_superloops_once
from orchestrator.timezone_policy import (
    UTC_TIMEZONE_NAME,
    aware_in_timezone,
    canonical_timezone_name,
    format_epoch,
    resolve_local_wall_time,
    timezone_for_name,
    utc_datetime_from_epoch,
)

scheduler_logger = logging.getLogger("BridgeU.Scheduler")

SCHEDULER_JOB_TIMEOUT_S = 30
PARKED_FOLLOWUP_TIMEOUT_S = 15
CRON_CATCHUP_THRESHOLD_S = 3600
LEGACY_RECOVERY_MIGRATION_MAX_AGE_S = 24 * 60 * 60
MAX_DELAY_MINUTES = 7 * 24 * 60
MAX_DELAY_MESSAGE_CHARS = 16_000
MAX_PENDING_DELAYS_PER_AGENT = 100
SCHEDULER_EXTERNAL_RECHECK_SECONDS = 60.0
SCHEDULER_AUXILIARY_RECHECK_SECONDS = 60.0
SCHEDULER_DUE_RETRY_SECONDS = 15.0

try:
    from croniter import croniter
    HAS_CRONITER = True
except ImportError:
    HAS_CRONITER = False
    print("[Scheduler] croniter not installed — using HH:MM fallback (this is fine)")


def _time_to_cron(hm: str) -> str:
    """Convert legacy 'HH:MM' time string to a cron expression '0 H * * *' or 'M H * * *'."""
    parts = hm.strip().split(":")
    if len(parts) == 2:
        hour = parts[0].lstrip("0") or "0"
        minute = parts[1].lstrip("0") or "0"
        return f"{minute} {hour} * * *"
    return hm  # already a cron expression or unrecognised — pass through


def _resolve_schedule(task: dict) -> str | None:
    """Return a cron expression for a task, supporting both new 'schedule' and legacy 'time' fields."""
    schedule = task.get("schedule")
    if schedule:
        return schedule.strip()
    legacy_time = task.get("time")
    if legacy_time:
        return _time_to_cron(legacy_time)
    return None


def _fallback_supports_schedule(schedule: str) -> bool:
    """Return True only for fixed HH:MM-style daily cron schedules.

    In fallback mode we intentionally support a very small subset:
    `M H * * *` where both minute and hour are literal integers.
    Interval-style cron such as `*/15 * * * *` must use heartbeats instead.
    """
    parts = schedule.split()
    if len(parts) != 5 or parts[2] != "*" or parts[3] != "*" or parts[4] != "*":
        return False
    try:
        minute = int(parts[0])
        hour = int(parts[1])
        return 0 <= minute <= 59 and 0 <= hour <= 23
    except (TypeError, ValueError):
        return False


def validate_cron_schedule(
    schedule: str,
    *,
    timezone_name: str = UTC_TIMEZONE_NAME,
) -> tuple[bool, str | None]:
    """Validate one five-field schedule against the active scheduler capability."""

    value = str(schedule or "").strip()
    if len(value.split()) != 5:
        return False, "Cron schedule must contain exactly five fields."
    if HAS_CRONITER:
        try:
            zone_name = canonical_timezone_name(timezone_name)
            base = datetime.now(timezone.utc).astimezone(timezone_for_name(zone_name))
            wall_base = base.replace(tzinfo=None)
            candidate = croniter(value, wall_base).get_next(datetime)
            resolve_local_wall_time(candidate, zone_name)
            return True, None
        except (ValueError, KeyError) as exc:
            return False, f"Invalid cron schedule: {exc}"
    if _fallback_supports_schedule(value):
        return True, None
    return (
        False,
        "This runtime lacks croniter and supports only fixed daily minute/hour schedules.",
    )


def next_cron_occurrence(
    schedule: str,
    *,
    now: datetime | None = None,
    timezone_name: str = UTC_TIMEZONE_NAME,
) -> datetime:
    """Return the next occurrence in one explicit recurring wall-clock zone."""

    zone_name = canonical_timezone_name(timezone_name)
    current = aware_in_timezone(
        now or datetime.now(timezone.utc),
        zone_name,
    )
    valid, error = validate_cron_schedule(
        schedule,
        timezone_name=zone_name,
    )
    if not valid:
        raise ValueError(error or "unsupported cron schedule")
    if HAS_CRONITER:
        iterator = croniter(schedule, current.replace(tzinfo=None))
        current_utc = current.astimezone(timezone.utc)
        for _ in range(3):
            wall_candidate = iterator.get_next(datetime)
            candidate = resolve_local_wall_time(wall_candidate, zone_name)
            # During a DST fold, fold=0 may already be behind a fold=1
            # current instant even when its wall clock appears later.
            if candidate.astimezone(timezone.utc) > current_utc:
                return candidate
        raise ValueError("cron schedule did not yield a future occurrence")
    minute_text, hour_text, *_rest = schedule.split()
    candidate = current.replace(
        hour=int(hour_text),
        minute=int(minute_text),
        second=0,
        microsecond=0,
    )
    return candidate if candidate > current else candidate + timedelta(days=1)


def _should_fire(
    schedule: str,
    last_run_ts: float,
    now_dt: datetime,
) -> float | None:
    """Check whether *schedule* has a fire time between *last_run_ts* (exclusive) and *now_dt* (inclusive).

    Return the number of seconds the task is late when a fire time is due.
    Return None when there is no due fire time.

    Uses croniter to iterate forward from last_run. If any scheduled time falls within
    (last_run, now], the task should fire.
    """
    zone_name = canonical_timezone_name(
        getattr(now_dt.tzinfo, "key", None) or UTC_TIMEZONE_NAME
    )
    current = aware_in_timezone(now_dt, zone_name)
    if not HAS_CRONITER:
        # Graceful fallback: match HH:MM only (legacy behaviour).
        # This handles simple "M H * * *" patterns.
        parts = schedule.split()
        if len(parts) == 5 and parts[2] == "*" and parts[3] == "*" and parts[4] == "*":
            try:
                minute = int(parts[0])
                hour = int(parts[1])
                current_hm = current.strftime("%H:%M")
                target_hm = f"{hour:02d}:{minute:02d}"
                if current_hm != target_hm:
                    return None
                # Ensure not already fired today.
                # If never run (last_run_ts=0), use today's date so it does NOT
                # fire immediately — it waits for the next scheduled occurrence.
                last_dt = (
                    utc_datetime_from_epoch(last_run_ts).astimezone(
                        timezone_for_name(zone_name)
                    )
                    if last_run_ts
                    else current
                )
                if last_dt.date() < current.date():
                    return 0.0
                return None
            except (ValueError, TypeError):
                return None
        return None

    try:
        # If last_run_ts is 0 (never run), use now_dt as the base so the next
        # scheduled time is calculated forward from *now*, not from year 2000.
        # This prevents new cron jobs from firing immediately on first scheduler tick.
        last_dt = (
            utc_datetime_from_epoch(last_run_ts).astimezone(
                timezone_for_name(zone_name)
            )
            if last_run_ts
            else current
        )
        wall_next = croniter(
            schedule,
            last_dt.replace(tzinfo=None),
        ).get_next(datetime)
        next_fire = resolve_local_wall_time(wall_next, zone_name)
        if next_fire <= current:
            return (current - next_fire).total_seconds()
        return None
    except (ValueError, KeyError) as e:
        scheduler_logger.error(f"Invalid cron expression '{schedule}': {e}")
        return None


def _runtime_busy(runtime) -> bool:
    checker = getattr(runtime, "_backend_busy", None)
    if callable(checker):
        try:
            return bool(checker())
        except Exception:
            pass
    metadata_reader = getattr(runtime, "get_runtime_metadata", None)
    if callable(metadata_reader):
        try:
            metadata = metadata_reader()
        except Exception:
            metadata = {}
        if isinstance(metadata, Mapping):
            try:
                queue_depth = max(0, int(metadata.get("queue_depth") or 0))
                detached = max(
                    0, int(metadata.get("detached_request_count") or 0)
                )
            except (TypeError, ValueError):
                queue_depth = 0
                detached = 0
            if bool(metadata.get("is_generating")) or queue_depth or detached:
                return True
    queue = getattr(runtime, "queue", None)
    queue_busy = bool(queue is not None and hasattr(queue, "empty") and not queue.empty())
    return bool(getattr(runtime, "is_generating", False) or queue_busy)


class TaskScheduler:
    def __init__(
        self,
        tasks_path: Path,
        state_path: Path,
        runtimes: list | None,
        authorized_id: int,
        skill_manager=None,
        orchestrator=None,
        enterprise_lease_store=None,
        enterprise_lease_name: str = "superloop-scheduler",
        enterprise_lease_holder: str = "local",
        enterprise_lease_ttl_seconds: int = 60,
        timezone_name: str | None = None,
    ):
        self.tasks_path = tasks_path
        self.state_path = state_path
        self.active_heartbeats_path = tasks_path.parent / "managed_active_heartbeats.json"
        self.runtimes = {rt.name: rt for rt in (runtimes or [])}
        self.authorized_id = authorized_id
        self.skill_manager = skill_manager
        self.orchestrator = orchestrator
        self.enterprise_lease_store = enterprise_lease_store
        self.enterprise_lease_name = enterprise_lease_name
        self.enterprise_lease_holder = enterprise_lease_holder
        self.enterprise_lease_ttl_seconds = enterprise_lease_ttl_seconds
        self.configured_timezone_name = (
            canonical_timezone_name(timezone_name) if timezone_name else None
        )
        self.timezone_name = self.configured_timezone_name or UTC_TIMEZONE_NAME
        self._tasks_cache: dict[str, Any] | None = None
        self._tasks_signature: tuple[Any, ...] | None = None
        self._wake_event = asyncio.Event()
        self._next_auxiliary_scan_at = 0.0
        self._scheduled_retry_not_before = 0.0
        register_wakeup = getattr(self.skill_manager, "set_scheduler_wakeup", None)
        if callable(register_wakeup):
            register_wakeup(self.wake)
        self.state = self._load_state()
        self.state.setdefault("heartbeats", {})
        self.state.setdefault("crons", {})
        self.state.setdefault("nudges", {})
        self.state.setdefault("nudge_leases", {})
        self.state.setdefault("missed_crons", {})
        self.state.setdefault("missed_heartbeats", {})
        self.state.setdefault("recovery_batches", {})
        delayed_messages = self.state.setdefault("delayed_messages", {})
        if not isinstance(delayed_messages, dict):
            self.state["delayed_messages"] = {}
        self._delay_lock = asyncio.Lock()
        self._recovery_lock = asyncio.Lock()
        self.stop_fences = AgentStopFenceStore(stop_fence_path(self.state_path.parent))
        if self._prepare_recovery_state():
            self._save_state()
        # Only the first successful scheduler pass is downtime recovery. Later
        # ticks must keep normal due jobs independent, even when several share
        # the same interval or cron boundary.
        self._startup_recovery_pending = True

    def wake(self) -> None:
        """Wake the existing scheduler after an in-process durable mutation."""

        self._wake_event.set()

    @staticmethod
    def _file_signature(path: Path) -> tuple[int, int] | None:
        try:
            stat = path.stat()
        except FileNotFoundError:
            return None
        return stat.st_mtime_ns, stat.st_size

    def _task_file_signature(self) -> tuple[Any, ...]:
        return (
            self._file_signature(self.tasks_path),
            self._file_signature(self.active_heartbeats_path),
        )

    def _job_timezone_name(self, job: Mapping[str, Any]) -> str:
        return canonical_timezone_name(job.get("timezone") or self.timezone_name)

    def _format_job_instant(
        self,
        value: datetime,
        job: Mapping[str, Any],
        *,
        include_iana: bool = True,
    ) -> str:
        aware = (
            value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        )
        return format_epoch(
            aware.timestamp(),
            timezone_name=self._job_timezone_name(job),
            timespec="minutes",
            include_iana=include_iana,
        )

    def _runtime_map(self):
        if self.orchestrator is not None:
            return {rt.name: rt for rt in getattr(self.orchestrator, "runtimes", []) if getattr(rt, "startup_success", False)}
        return dict(self.runtimes)

    def _next_scheduled_deadline(
        self,
        tasks: Mapping[str, Any],
        *,
        now: float,
        now_dt: datetime,
    ) -> float | None:
        if self._startup_recovery_pending:
            return now
        deadlines: list[float] = []
        for batch in (self.state.get("recovery_batches") or {}).values():
            if (
                isinstance(batch, dict)
                and batch.get("status") in {"pending", "running"}
                and batch.get("notice_status") != "sent"
            ):
                deadlines.append(float(batch.get("notice_attempted_at") or 0) + 60)
        for record in self._delayed_message_records().values():
            if isinstance(record, dict):
                deadlines.append(float(record.get("due_at") or now))
        for key, state_key in (("heartbeats", "heartbeats"), ("nudges", "nudges")):
            for job in tasks.get(key, []):
                if not isinstance(job, dict) or not job.get("enabled", False):
                    continue
                interval = max(1, int(job.get("interval_seconds") or 60))
                last_run = float(self.state.get(state_key, {}).get(job.get("id"), 0) or 0)
                deadlines.append(now if not last_run else last_run + interval)
        for job in tasks.get("crons", []):
            if not isinstance(job, dict) or not job.get("enabled", False):
                continue
            schedule = _resolve_schedule(job)
            if not schedule:
                continue
            timezone_name = self._job_timezone_name(job)
            last_run = self._get_cron_last_run(
                str(job.get("id") or ""), timezone_name=timezone_name
            )
            if not last_run:
                deadlines.append(now)
                continue
            cron_now = now_dt.astimezone(timezone_for_name(timezone_name))
            if _should_fire(schedule, last_run, cron_now) is not None:
                deadlines.append(now)
                continue
            try:
                deadlines.append(
                    next_cron_occurrence(
                        schedule,
                        now=cron_now,
                        timezone_name=timezone_name,
                    ).timestamp()
                )
            except ValueError:
                continue
        if not deadlines:
            return None
        deadline = min(deadlines)
        if deadline <= now < self._scheduled_retry_not_before:
            return self._scheduled_retry_not_before
        return deadline

    def _scheduled_work_due(
        self,
        tasks: Mapping[str, Any],
        *,
        now: float,
        now_dt: datetime,
    ) -> bool:
        deadline = self._next_scheduled_deadline(tasks, now=now, now_dt=now_dt)
        return deadline is not None and deadline <= now

    def _next_wait_seconds(self, tasks: Mapping[str, Any]) -> float:
        now = time.time()
        now_dt = datetime.now(timezone.utc)
        deadlines = [
            now + SCHEDULER_EXTERNAL_RECHECK_SECONDS,
            max(now, self._next_auxiliary_scan_at),
        ]
        scheduled = self._next_scheduled_deadline(
            tasks, now=now, now_dt=now_dt
        )
        if scheduled is not None:
            deadlines.append(scheduled)
        return max(0.01, min(deadlines) - now)

    def idle_estimate(
        self, *, now: float | None = None
    ) -> tuple[float | None, bool, str]:
        """``(next start, reliable, reason)`` for callers that need certainty.

        ``next_start_estimate`` cannot distinguish "nothing is scheduled" from
        "the task file could not be read": both come back as ``None``.  An
        automatic upgrade must not treat an unreadable schedule as unlimited
        free time, so this variant says which one it is.
        """

        instant = time.time() if now is None else float(now)
        try:
            tasks = self._load_tasks(strict=True)
        except Exception:
            return None, False, "scheduler_unavailable"
        try:
            return (
                self._next_scheduled_deadline(
                    tasks, now=instant, now_dt=utc_datetime_from_epoch(instant)
                ),
                True,
                "",
            )
        except Exception:
            return None, False, "scheduler_unavailable"

    def next_start_estimate(self, *, now: float | None = None) -> float | None:
        """Epoch seconds of the next expected job start, or ``None``.

        This is the same deadline the run loop waits for, exposed so a caller
        that needs a quiet stretch (``/autoupdate``) reads the scheduler's own
        answer instead of keeping a second, drifting opinion.  A deadline that
        has already passed is returned as-is: it means work is due now, not a
        gap.
        """

        instant = time.time() if now is None else float(now)
        try:
            tasks = self._load_tasks()
        except Exception:
            return None
        try:
            return self._next_scheduled_deadline(
                tasks, now=instant, now_dt=utc_datetime_from_epoch(instant)
            )
        except Exception:
            return None

    def any_runtime_busy(self) -> bool:
        """True when any Agent is generating or has queued work to run."""

        for runtime in self._runtime_map().values():
            if _runtime_busy(runtime):
                return True
        return False

    async def _wait_for_work(self, tasks: Mapping[str, Any]) -> None:
        try:
            await asyncio.wait_for(
                self._wake_event.wait(), timeout=self._next_wait_seconds(tasks)
            )
        except asyncio.TimeoutError:
            return
        self._wake_event.clear()

    async def _refresh_worker_scheduler_context(self) -> None:
        """Publish changed recovery facts to active Function Workers."""

        workers = getattr(self.orchestrator, "function_workers", None)
        broadcast = getattr(workers, "broadcast_topology", None)
        if not callable(broadcast):
            return
        try:
            await broadcast()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            scheduler_logger.warning(
                "Scheduler recovery context refresh failed: %s",
                exc,
                exc_info=True,
            )

    def _load_state(self):
        if self.state_path.exists():
            try:
                return read_config_json(self.state_path)
            except Exception as e:
                scheduler_logger.error(f"Failed to load state: {e}")
                # Runtime display may continue from an empty view, but writes
                # must not replace an unreadable saved state with this fallback.
                return {
                    "heartbeats": {},
                    "crons": {},
                    "nudges": {},
                    "nudge_leases": {},
                    "missed_crons": {},
                    "missed_heartbeats": {},
                    "recovery_batches": {},
                    "delayed_messages": {},
                }
        return new_config_json(self.state_path, {
            "heartbeats": {},
            "crons": {},
            "nudges": {},
            "nudge_leases": {},
            "missed_crons": {},
            "missed_heartbeats": {},
            "recovery_batches": {},
            "delayed_messages": {},
        })

    def _save_state(self):
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            if not isinstance(self.state, ConfigDocument):
                raise ValueError(
                    "scheduler state is an unreadable fallback; refusing replacement"
                )
            write_config_json(self.state_path, self.state)
            return True
        except Exception as e:
            scheduler_logger.error(f"Failed to save state: {e}")
            return False

    def _delayed_message_records(self) -> dict[str, dict[str, Any]]:
        records = self.state.setdefault("delayed_messages", {})
        if not isinstance(records, dict):
            records = {}
            self.state["delayed_messages"] = records
        return records

    def count_delayed_messages(self, agent_name: str) -> int:
        wanted = str(agent_name or "")
        return sum(
            1
            for record in self._delayed_message_records().values()
            if isinstance(record, dict) and str(record.get("agent") or "") == wanted
        )

    def list_delayed_messages_now(self, agent_name: str) -> list[dict[str, Any]]:
        """Return a non-awaiting snapshot for status and legacy command adapters."""

        wanted = str(agent_name or "")
        records = [
            dict(record)
            for record in self._delayed_message_records().values()
            if isinstance(record, dict) and str(record.get("agent") or "") == wanted
        ]
        return sorted(
            records,
            key=lambda record: (
                float(record.get("due_at") or 0),
                float(record.get("created_at") or 0),
                str(record.get("id") or ""),
            ),
        )

    async def list_delayed_messages(self, agent_name: str) -> list[dict[str, Any]]:
        async with self._delay_lock:
            return self.list_delayed_messages_now(agent_name)

    async def schedule_delayed_message(
        self,
        *,
        agent_name: str,
        chat_id: int,
        prompt: str,
        delay_minutes: int,
        idempotency_key: str | None = None,
        now_ts: float | None = None,
        request_metadata: Mapping[str, Any] | None = None,
        deliver_to_telegram: bool = True,
    ) -> dict[str, Any]:
        message = str(prompt or "").strip()
        if not message:
            raise ValueError("Delayed message cannot be empty.")
        if len(message) > MAX_DELAY_MESSAGE_CHARS:
            raise ValueError(
                f"Delayed message cannot exceed {MAX_DELAY_MESSAGE_CHARS} characters."
            )
        try:
            minutes = int(delay_minutes)
        except (TypeError, ValueError) as exc:
            raise ValueError("Delay must be a whole number of minutes.") from exc
        if minutes < 1 or minutes > MAX_DELAY_MINUTES:
            raise ValueError(
                f"Delay must be between 1 and {MAX_DELAY_MINUTES} minutes."
            )

        agent = str(agent_name or "").strip()
        if not agent:
            raise ValueError("Delayed message requires an owning agent.")
        key = str(idempotency_key or "").strip()
        current = time.time() if now_ts is None else float(now_ts)
        metadata = dict(request_metadata or {})
        metadata.setdefault(
            "agent_stop_epoch",
            self.stop_fences.current(agent).epoch,
        )

        async with self._delay_lock:
            records = self._delayed_message_records()
            if key:
                for existing in records.values():
                    if (
                        isinstance(existing, dict)
                        and str(existing.get("agent") or "") == agent
                        and str(existing.get("idempotency_key") or "") == key
                    ):
                        result = dict(existing)
                        result["deduplicated"] = True
                        return result

            if self.count_delayed_messages(agent) >= MAX_PENDING_DELAYS_PER_AGENT:
                raise ValueError(
                    f"Agent {agent} already has the maximum of "
                    f"{MAX_PENDING_DELAYS_PER_AGENT} delayed messages."
                )

            delay_id = f"delay-{uuid4().hex[:10]}"
            metadata.setdefault("origin_kind", "delayed_message")
            metadata.setdefault("origin_id", delay_id)
            record: dict[str, Any] = {
                "id": delay_id,
                "agent": agent,
                "chat_id": int(chat_id),
                "prompt": message,
                "summary": _safe_excerpt(message),
                "created_at": current,
                "due_at": current + minutes * 60,
                "created_at_utc": utc_datetime_from_epoch(current).isoformat(),
                "due_at_utc": utc_datetime_from_epoch(
                    current + minutes * 60
                ).isoformat(),
                "source_timezone": self.timezone_name,
                "delay_minutes": minutes,
                "attempts": 0,
                "deliver_to_telegram": bool(deliver_to_telegram),
            }
            if metadata:
                record["request_metadata"] = metadata
                session_id = str(metadata.get("session_id") or "").strip()
                if session_id:
                    record["session_id"] = session_id
            if key:
                record["idempotency_key"] = key
            records[delay_id] = record
            if not self._save_state():
                records.pop(delay_id, None)
                raise RuntimeError("Could not persist delayed message state.")
            self.wake()
            scheduler_logger.info(
                "Scheduled delayed message %s for %s in %s minute(s).",
                delay_id,
                agent,
                minutes,
            )
            return dict(record)

    async def cancel_delayed_messages(
        self,
        agent_name: str,
        *,
        delay_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        async with self._delay_lock:
            return self._cancel_delayed_messages_unlocked(
                agent_name,
                delay_ids=delay_ids,
            )

    async def restore_delayed_message(
        self,
        record: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Put a cancelled delayed message back exactly as it was persisted.

        The original id, due time and creation time are kept: a reboot hands
        back the record it removed instead of rebuilding a copy from a rounded
        remaining time. An id that is already scheduled is left untouched.
        """
        item = dict(record or {})
        delay_id = str(item.get("id") or "").strip()
        agent = str(item.get("agent") or "").strip()
        if not delay_id or not agent:
            raise ValueError("delayed message record needs an id and an agent")
        async with self._delay_lock:
            records = self._delayed_message_records()
            existing = records.get(delay_id)
            if isinstance(existing, dict):
                return dict(existing)
            records[delay_id] = item
            if not self._save_state():
                records.pop(delay_id, None)
                raise RuntimeError("Could not persist delayed message state.")
            self.wake()
            scheduler_logger.info(
                "Restored delayed message %s for %s (due at %s).",
                delay_id,
                agent,
                item.get("due_at"),
            )
            return dict(item)

    def cancel_delayed_messages_now(
        self,
        agent_name: str,
        *,
        delay_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Synchronously cancel records for legacy private-command adapters."""

        if self._delay_lock.locked():
            raise RuntimeError("Delayed-message state is busy; retry the queue command.")
        return self._cancel_delayed_messages_unlocked(
            agent_name,
            delay_ids=delay_ids,
        )

    def _cancel_delayed_messages_unlocked(
        self,
        agent_name: str,
        *,
        delay_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        wanted_agent = str(agent_name or "")
        wanted_ids = {str(value) for value in delay_ids} if delay_ids is not None else None
        records = self._delayed_message_records()
        selected = {
            delay_id: dict(record)
            for delay_id, record in records.items()
            if isinstance(record, dict)
            and str(record.get("agent") or "") == wanted_agent
            and (wanted_ids is None or delay_id in wanted_ids)
        }
        if not selected:
            return []
        for delay_id in selected:
            records.pop(delay_id, None)
        if not self._save_state():
            records.update(selected)
            raise RuntimeError("Could not persist delayed-message cancellation.")
        self.wake()
        scheduler_logger.info(
            "Cancelled %s delayed message(s) for %s.",
            len(selected),
            wanted_agent,
        )
        return list(selected.values())

    async def dispatch_due_delayed_messages(
        self,
        runtime_map: dict[str, Any],
        *,
        now_ts: float | None = None,
    ) -> int:
        current = time.time() if now_ts is None else float(now_ts)
        async with self._delay_lock:
            due = [
                dict(record)
                for record in self._delayed_message_records().values()
                if isinstance(record, dict) and float(record.get("due_at") or 0) <= current
            ]
        due.sort(
            key=lambda record: (
                float(record.get("due_at") or 0),
                float(record.get("created_at") or 0),
                str(record.get("id") or ""),
            )
        )

        dispatched = 0
        for snapshot in due:
            agent_name = str(snapshot.get("agent") or "")
            runtime = runtime_map.get(agent_name)
            if runtime is None:
                continue
            delay_id = str(snapshot.get("id") or "")
            async with runtime_pending.pending_lock(runtime):
                async with self._delay_lock:
                    records = self._delayed_message_records()
                    record = records.get(delay_id)
                    if (
                        not isinstance(record, dict)
                        or str(record.get("agent") or "") != agent_name
                        or float(record.get("due_at") or 0) > current
                    ):
                        continue
                    try:
                        enqueue_options: dict[str, Any] = {}
                        request_metadata = record.get("request_metadata")
                        enqueue_options["request_metadata"] = (
                            dict(request_metadata)
                            if isinstance(request_metadata, dict)
                            else {}
                        )
                        if not bool(record.get("deliver_to_telegram", True)):
                            enqueue_options["deliver_to_telegram"] = False
                        request_id = await runtime.enqueue_request(
                            record["chat_id"],
                            str(record["prompt"]),
                            "text",
                            str(record.get("summary") or _safe_excerpt(str(record["prompt"]))),
                            **enqueue_options,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        record["attempts"] = int(record.get("attempts") or 0) + 1
                        record["last_attempt_at"] = current
                        record["last_error"] = f"{type(exc).__name__}: {exc}"[:500]
                        self._save_state()
                        scheduler_logger.error(
                            "Delayed message %s enqueue failed for %s: %s",
                            delay_id,
                            agent_name,
                            exc,
                        )
                        continue
                    if not request_id:
                        record["attempts"] = int(record.get("attempts") or 0) + 1
                        record["last_attempt_at"] = current
                        record["last_error"] = "enqueue_request returned no request id"
                        self._save_state()
                        continue

                    append_entry = getattr(runtime, "append_conversation_entry", None)
                    if callable(append_entry):
                        try:
                            append_entry("user", str(record["prompt"]), "text")
                        except Exception as exc:
                            scheduler_logger.warning(
                                "Delayed message %s transcript append failed for %s: %s",
                                delay_id,
                                agent_name,
                                exc,
                            )
                    records.pop(delay_id, None)
                    if not self._save_state():
                        scheduler_logger.error(
                            "Delayed message %s was queued as %s but state cleanup was not persisted.",
                            delay_id,
                            request_id,
                        )
                    scheduler_logger.info(
                        "Dispatched delayed message %s for %s as %s.",
                        delay_id,
                        agent_name,
                        request_id,
                    )
                    dispatched += 1
        return dispatched

    def _prepare_recovery_state(self) -> bool:
        """Repair interrupted batches and migrate recent pre-batch notices."""
        changed = False
        batches = self.state.setdefault("recovery_batches", {})
        for batch in batches.values():
            if not isinstance(batch, dict):
                continue
            if batch.get("status") == "running":
                batch["status"] = "pending"
                batch["interrupted_while_running"] = True
                changed = True

        represented = {
            (str(batch.get("agent")), str(item.get("kind")), str(item.get("task_id")))
            for batch in batches.values()
            if isinstance(batch, dict) and batch.get("status") in {"pending", "running"}
            for item in (batch.get("items") or [])
            if isinstance(item, dict)
        }
        now = time.time()
        tasks = self._load_tasks()
        task_lookup = {
            (kind, str(job.get("id"))): job
            for kind, key in (("cron", "crons"), ("heartbeat", "heartbeats"))
            for job in tasks.get(key, [])
            if isinstance(job, dict) and job.get("id")
        }
        migrated_by_agent: dict[str, list[dict[str, Any]]] = {}
        migrated_notice_time: dict[str, float] = {}
        for kind, state_key in (("cron", "missed_crons"), ("heartbeat", "missed_heartbeats")):
            records = self.state.get(state_key) or {}
            if not isinstance(records, dict):
                continue
            for task_id, record in records.items():
                if not isinstance(record, dict):
                    continue
                agent_name = str(record.get("agent") or "")
                noticed_at = float(record.get("noticed_at") or 0)
                if (
                    not agent_name
                    or not noticed_at
                    or now - noticed_at > LEGACY_RECOVERY_MIGRATION_MAX_AGE_S
                    or (agent_name, kind, str(task_id)) in represented
                ):
                    continue
                job = task_lookup.get((kind, str(task_id)))
                if not job:
                    continue
                missed_by = max(0.0, float(record.get("missed_by_seconds") or 0))
                if kind == "cron":
                    schedule = str(record.get("schedule") or _resolve_schedule(job) or "")
                    first_due = noticed_at - missed_by
                    occurrences = scheduler_recovery.collect_cron_occurrences(
                        schedule,
                        first_due - 1.0,
                        utc_datetime_from_epoch(noticed_at).astimezone(
                            timezone_for_name(self._job_timezone_name(job))
                        ),
                        croniter_cls=croniter if HAS_CRONITER else None,
                        fallback_missed_by_seconds=missed_by,
                        timezone_name=self._job_timezone_name(job),
                    )
                else:
                    interval = int(record.get("interval_seconds") or job.get("interval_seconds") or 1)
                    last_run = noticed_at - missed_by - interval
                    occurrences = scheduler_recovery.collect_heartbeat_occurrences(last_run, interval, noticed_at)
                migrated_by_agent.setdefault(agent_name, []).append(
                    self._build_recovery_item(job, kind=kind, occurrences=occurrences)
                )
                migrated_notice_time[agent_name] = max(migrated_notice_time.get(agent_name, 0), noticed_at)

        for agent_name, items in migrated_by_agent.items():
            noticed_at = migrated_notice_time[agent_name]
            batch_id = scheduler_recovery.new_batch_id(agent_name, noticed_at)
            batch = {
                "batch_id": batch_id,
                "agent": agent_name,
                "status": "pending",
                "created_at": noticed_at,
                "notice_status": "sent",
                "notified_at": noticed_at,
                "legacy_migrated": True,
                "items": items,
            }
            batch["notice_text"] = scheduler_recovery.render_notice(batch)
            batches[batch_id] = batch
            changed = True
            scheduler_logger.info(
                "Migrated legacy scheduler recovery state for %s into batch %s (%s task(s)).",
                agent_name,
                batch_id,
                len(items),
            )
        return changed

    def _build_recovery_item(
        self,
        job: dict[str, Any],
        *,
        kind: str,
        occurrences: dict[str, Any],
    ) -> dict[str, Any]:
        occurrence_fields = {
            key: occurrences.get(key)
            for key in (
                "missed_count",
                "missed_count_capped",
                "first_due_at",
                "last_due_at",
                "due_at",
                "missed_by_seconds",
            )
        }
        item = {
            "task_id": str(job.get("id") or "?"),
            "kind": kind,
            "agent": str(job.get("agent") or ""),
            "action": str(job.get("action") or "enqueue_prompt"),
            "description": scheduler_recovery.task_description(job),
            "prompt_excerpt": scheduler_recovery.task_description(
                {"prompt": job.get("prompt") or job.get("args") or ""},
                limit=800,
            ),
            "replay_limit": scheduler_recovery.recovery_limit(job, kind),
            "timezone": self._job_timezone_name(job),
            **occurrence_fields,
        }
        if kind == "cron":
            item["schedule"] = _resolve_schedule(job)
        else:
            item["interval_seconds"] = int(job.get("interval_seconds") or 0)
        return item

    def _load_tasks(self, *, strict: bool = False):
        """Load the task file.

        A read or parse failure degrades to an empty schedule so the run loop
        keeps serving, but that empty schedule is *not* evidence that nothing
        is scheduled: it is never cached, and ``strict`` callers get the error
        instead of an optimistic answer.
        """

        # Mind the gap:
        # - Heartbeats are for interval loops ("every 10 minutes until done").
        # - Crons are only for fixed wall-clock schedules.
        # We validate this when loading tasks so unsupported interval crons do
        # not silently seed and then never fire in fallback mode.
        def is_managed_active_heartbeat(job: dict) -> bool:
            return (
                isinstance(job, dict)
                and (
                    job.get("managed_by") == "active-command"
                    or str(job.get("id", "")).endswith("-active-heartbeat")
                )
            )

        signature = self._task_file_signature()
        if self._tasks_cache is not None and signature == self._tasks_signature:
            return self._tasks_cache

        readable = True
        if not self.tasks_path.exists():
            tasks = new_config_json(
                self.tasks_path,
                {"heartbeats": [], "crons": [], "nudges": []},
            )
        else:
            try:
                tasks = read_config_json(self.tasks_path)
            except Exception as e:
                scheduler_logger.error(f"Failed to load tasks: {e}")
                if strict:
                    raise
                readable = False
                tasks = {"heartbeats": [], "crons": [], "nudges": []}
        tasks.setdefault("heartbeats", [])
        tasks.setdefault("crons", [])
        tasks.setdefault("nudges", [])

        valid_crons = []
        for job in tasks.get("crons", []):
            try:
                job["timezone"] = self._job_timezone_name(job)
            except ValueError as exc:
                scheduler_logger.error(
                    "Rejecting cron %s for agent %s: %s",
                    job.get("id", "<unknown>"),
                    job.get("agent", "<unknown>"),
                    exc,
                )
                continue
            schedule = _resolve_schedule(job)
            if not schedule:
                valid_crons.append(job)
                continue
            if HAS_CRONITER or _fallback_supports_schedule(schedule):
                valid_crons.append(job)
                continue
            scheduler_logger.error(
                "Rejecting cron %s for agent %s: fallback mode only supports fixed daily HH:MM schedules. "
                "Use a heartbeat for interval loops such as every 10 or 15 minutes. Unsupported schedule: %s",
                job.get("id", "<unknown>"),
                job.get("agent", "<unknown>"),
                schedule,
            )
        tasks["crons"] = valid_crons

        heartbeats = [
            hb for hb in tasks.get("heartbeats", [])
            if not is_managed_active_heartbeat(hb)
        ]
        if self.active_heartbeats_path.exists():
            try:
                payload = json.loads(
                    self.active_heartbeats_path.read_bytes().decode("utf-8-sig")
                )
                managed = payload if isinstance(payload, list) else payload.get("heartbeats", [])
                heartbeats.extend(
                    hb for hb in managed
                    if isinstance(hb, dict) and is_managed_active_heartbeat(hb)
                )
            except Exception as e:
                scheduler_logger.error(f"Failed to load managed active heartbeats: {e}")
                if strict:
                    raise
                readable = False

        tasks["heartbeats"] = heartbeats
        if readable:
            self._tasks_cache = tasks
            self._tasks_signature = self._task_file_signature()
        return tasks

    def _save_tasks(self, tasks: dict):
        try:
            if not isinstance(tasks, ConfigDocument):
                raise ValueError(
                    "tasks are an unreadable fallback; refusing replacement"
                )
            write_config_json(self.tasks_path, tasks)
            self._tasks_signature = None
            self.wake()
            return True
        except Exception as e:
            scheduler_logger.error(f"Failed to save tasks: {e}")
            return False

    def _get_cron_last_run(
        self,
        task_id: str,
        *,
        timezone_name: str,
    ) -> float:
        """Get last run timestamp for a cron task, handling both old date-string and new timestamp formats."""
        raw = self.state["crons"].get(task_id)
        if raw is None:
            return 0.0
        if isinstance(raw, (int, float)):
            return float(raw)
        # Legacy: stored as "YYYY-MM-DD" string — convert to midnight timestamp
        if isinstance(raw, str):
            try:
                dt = datetime.strptime(raw, "%Y-%m-%d")
                return (
                    resolve_local_wall_time(dt, timezone_name)
                    .astimezone(timezone.utc)
                    .timestamp()
                )
            except ValueError:
                return 0.0
        return 0.0

    def _disable_nudge(self, task_id: str, *, reason: str) -> bool:
        tasks = self._load_tasks()
        changed = False
        for job in tasks.get("nudges", []):
            if job.get("id") != task_id:
                continue
            job["enabled"] = False
            meta = job.setdefault("nudge_meta", {})
            meta["stopped_reason"] = reason
            changed = True
            break
        if changed:
            self._save_tasks(tasks)
        return changed

    def _nudge_leases(self) -> dict[str, dict[str, Any]]:
        leases = self.state.setdefault("nudge_leases", {})
        if not isinstance(leases, dict):
            leases = {}
            self.state["nudge_leases"] = leases
        return leases

    @staticmethod
    def _request_is_outstanding(runtime: Any, request_id: str) -> bool:
        wanted = str(request_id or "")
        if not wanted:
            return False
        for attribute in ("_outstanding_request_ids", "_background_request_ids"):
            values = getattr(runtime, attribute, None)
            if isinstance(values, (set, frozenset, list, tuple)) and wanted in {
                str(value) for value in values
            }:
                return True
        for attribute in ("_request_listeners", "listeners"):
            listeners = getattr(runtime, attribute, None)
            if isinstance(listeners, Mapping) and wanted in listeners:
                return True
        current = getattr(runtime, "current_request_meta", None)
        if isinstance(current, Mapping) and str(current.get("request_id") or "") == wanted:
            return True
        metadata_reader = getattr(runtime, "get_runtime_metadata", None)
        if callable(metadata_reader):
            try:
                metadata = metadata_reader()
            except Exception:
                metadata = {}
            current = (
                metadata.get("current_request_meta")
                if isinstance(metadata, Mapping)
                else None
            )
            if isinstance(current, Mapping) and str(
                current.get("request_id") or ""
            ) == wanted:
                return True
        return False

    def _release_nudge_lease(
        self,
        task_id: str,
        *,
        invocation_id: str | None = None,
    ) -> bool:
        lease = self._nudge_leases().get(task_id)
        if not isinstance(lease, dict):
            return False
        if invocation_id and str(lease.get("invocation_id") or "") != str(
            invocation_id
        ):
            return False
        self._nudge_leases().pop(task_id, None)
        self._save_state()
        return True

    def _nudge_lease_is_active(
        self,
        task_id: str,
        *,
        agent_name: str,
        runtime: Any,
    ) -> bool:
        lease = self._nudge_leases().get(task_id)
        if not isinstance(lease, dict):
            return False
        current_epoch = self.stop_fences.current(agent_name).epoch
        try:
            lease_epoch = int(lease.get("agent_stop_epoch") or 0)
        except (TypeError, ValueError):
            lease_epoch = -1
        if lease_epoch != current_epoch:
            self._release_nudge_lease(task_id)
            scheduler_logger.info(
                "Released stale nudge lease %s after Agent stop epoch changed.",
                task_id,
            )
            return False
        request_id = str(lease.get("request_id") or "")
        if request_id and self._request_is_outstanding(runtime, request_id):
            return True
        if _runtime_busy(runtime):
            return True
        self._release_nudge_lease(task_id)
        scheduler_logger.info(
            "Released recovered nudge lease %s because its request is no longer active.",
            task_id,
        )
        return False

    async def _agent_has_managed_background_work(self, agent_name: str) -> bool:
        manager = getattr(self.orchestrator, "background_job_manager", None)
        list_jobs = getattr(manager, "list", None)
        if not callable(list_jobs):
            return False
        records = list_jobs(
            agent=agent_name,
            states=NONTERMINAL_STATES,
            limit=1,
        )
        if inspect.isawaitable(records):
            records = await records
        return bool(records)

    def _register_nudge_completion_listener(
        self,
        runtime,
        task_id: str,
        request_id: str | None,
        *,
        invocation_id: str,
        agent_stop_epoch: int,
    ) -> None:
        if not request_id:
            return
        register = getattr(runtime, "register_request_listener", None)
        if not callable(register):
            return

        marker = f"NUDGE_COMPLETE:{task_id}"

        def _on_result(payload: dict) -> None:
            self._release_nudge_lease(
                task_id,
                invocation_id=invocation_id,
            )
            if self.stop_fences.current(getattr(runtime, "name", "")).epoch != int(
                agent_stop_epoch
            ):
                scheduler_logger.info(
                    "Ignored stale completion for nudge %s after Agent stop.",
                    task_id,
                )
                return
            text = str((payload or {}).get("text") or "")
            if not any(line.strip() == marker for line in text.splitlines()):
                return
            if self._disable_nudge(task_id, reason="exit_condition_met"):
                scheduler_logger.info("Nudge %s completed by response marker.", task_id)

        register(request_id, _on_result)

    async def _run_scheduler_action(
        self,
        action_coro,
        *,
        task_kind: str,
        task_id: str,
        agent_name: str,
    ) -> bool:
        try:
            result = await action_coro
            ok: bool | None = None
            detail = ""
            if isinstance(result, bool):
                ok = result
            elif (
                isinstance(result, (tuple, list))
                and result
                and isinstance(result[0], bool)
            ):
                ok = result[0]
                if len(result) > 1 and result[1] is not None:
                    detail = _safe_excerpt(str(result[1]))
            if ok is False:
                scheduler_logger.error(
                    "%s %s for %s reported failure%s",
                    task_kind,
                    task_id,
                    agent_name,
                    f": {detail}" if detail else "",
                )
                return False
            return True
        except asyncio.CancelledError:
            raise
        except Exception as e:
            scheduler_logger.error(
                f"{task_kind} {task_id} for {agent_name} failed: {e}",
                exc_info=True,
            )
            return False

    def _acquire_enterprise_scheduler_lease(self) -> bool:
        if self.enterprise_lease_store is None:
            return True
        try:
            attempt = self.enterprise_lease_store.acquire(
                self.enterprise_lease_name,
                holder_id=self.enterprise_lease_holder,
                ttl_seconds=self.enterprise_lease_ttl_seconds,
                metadata={"component": "task-scheduler"},
            )
        except Exception as e:
            scheduler_logger.error("Enterprise scheduler lease acquire failed: %s", e, exc_info=True)
            return False
        if not attempt.acquired:
            scheduler_logger.info(
                "Skipping scheduler tick because enterprise lease %s is held by %s.",
                self.enterprise_lease_name,
                attempt.current_holder_id,
            )
            return False
        return True

    def _release_enterprise_scheduler_lease(self) -> None:
        if self.enterprise_lease_store is None:
            return
        try:
            self.enterprise_lease_store.release(
                self.enterprise_lease_name,
                holder_id=self.enterprise_lease_holder,
            )
        except Exception as e:
            scheduler_logger.error("Enterprise scheduler lease release failed: %s", e, exc_info=True)

    def _job_owner_mismatch(self, job: dict, *, task_kind: str, task_id: str, agent_name: str) -> str | None:
        label = ownership_mismatch_label(job)
        if not label:
            return None
        scheduler_logger.error(
            "Blocking %s %s for %s: %s. Review the task owner before enabling it.",
            task_kind,
            task_id,
            agent_name,
            label,
        )
        return label

    def _create_recovery_batch(
        self,
        *,
        agent_name: str,
        items: list[dict[str, Any]],
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        created_at = float(now_ts if now_ts is not None else time.time())
        batch_id = scheduler_recovery.new_batch_id(agent_name, created_at)
        serialized_items = [
            self._build_recovery_item(
                item["job"],
                kind=str(item.get("kind") or "job"),
                occurrences=item,
            )
            for item in items
        ]
        batch = {
            "batch_id": batch_id,
            "agent": agent_name,
            "status": "pending",
            "created_at": created_at,
            "notice_status": "pending",
            "items": serialized_items,
        }
        batch["notice_text"] = scheduler_recovery.render_notice(batch)
        self.state.setdefault("recovery_batches", {})[batch_id] = batch
        # Persist before delivery so a crash after sending cannot lose the
        # actionable context or create a duplicate logical batch.
        self._save_state()
        return batch

    async def _deliver_recovery_notice(self, runtime, batch: dict[str, Any]) -> bool:
        sender = getattr(runtime, "enqueue_request", None)
        if not callable(sender):
            scheduler_logger.error(
                "Cannot deliver scheduler recovery batch %s: runtime %s has no request admission path.",
                batch.get("batch_id"),
                batch.get("agent"),
            )
            return False
        try:
            locale = ui_language.preferred_locale(
                runtime,
                actor_id=self.authorized_id,
            )
            notice = scheduler_recovery.render_notice(batch, locale=locale)
            request_id = await asyncio.wait_for(
                sender(
                    chat_id=self.authorized_id,
                    prompt=scheduler_recovery.render_agent_request(
                        batch,
                        locale=locale,
                    ),
                    source=scheduler_recovery.RECOVERY_CONVERSATION_SOURCE,
                    summary=f"Scheduler Recovery Question [{batch.get('batch_id')}]",
                    habit_learning_eligible=False,
                    scheduler_context={
                        "kind": "recovery_decision",
                        "task_id": str(batch.get("batch_id") or ""),
                        "trigger": "recovery",
                    },
                    request_metadata={
                        "session_surface": scheduler_recovery.RECOVERY_CONVERSATION_SURFACE,
                        "session_channel_key": scheduler_recovery.RECOVERY_CONVERSATION_CHANNEL,
                        "session_message_text": notice,
                        "session_message_display_text": notice,
                        "scheduler_recovery": {
                            "batch_id": str(batch.get("batch_id") or ""),
                        },
                    },
                    idempotency_key=(
                        f"scheduler-recovery-question:{batch.get('batch_id')}"
                    ),
                ),
                timeout=SCHEDULER_JOB_TIMEOUT_S,
            )
            delivered = bool(request_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            delivered = False
            scheduler_logger.error(
                "Canonical scheduler recovery question %s failed: %s",
                batch.get("batch_id"),
                exc,
                exc_info=True,
            )
        batch["notice_attempted_at"] = time.time()
        if delivered:
            batch["notice_status"] = "sent"
            batch["notified_at"] = time.time()
            batch["notice_request_id"] = str(request_id)
        else:
            batch["notice_status"] = "retry"
        self._save_state()
        return delivered

    async def _notify_missed_jobs_grouped(
        self,
        *,
        runtime_map: dict,
        agent_name: str,
        items: list[dict],
    ) -> dict[str, Any] | None:
        if not items:
            return None
        rt = runtime_map.get(agent_name)
        if rt is None:
            return None
        batch = self._create_recovery_batch(agent_name=agent_name, items=items)
        await self._deliver_recovery_notice(rt, batch)
        await self._refresh_worker_scheduler_context()
        return batch

    def _agent_recovery_batches(self, agent_name: str) -> list[dict[str, Any]]:
        return [
            batch
            for batch in (self.state.get("recovery_batches") or {}).values()
            if isinstance(batch, dict) and batch.get("agent") == agent_name
        ]

    def build_recovery_context(self, agent_name: str) -> str:
        return scheduler_recovery.render_context(
            self._agent_recovery_batches(agent_name),
            now_ts=time.time(),
        )

    async def _retry_pending_recovery_notices(
        self,
        runtime_map: dict[str, Any],
        *,
        now_ts: float,
    ) -> None:
        for batch in (self.state.get("recovery_batches") or {}).values():
            if (
                not isinstance(batch, dict)
                or batch.get("status") not in {"pending", "running"}
                or batch.get("notice_status") == "sent"
            ):
                continue
            last_attempt = float(batch.get("notice_attempted_at") or 0)
            if now_ts - last_attempt < 60:
                continue
            runtime = runtime_map.get(str(batch.get("agent") or ""))
            if runtime is not None:
                await self._deliver_recovery_notice(runtime, batch)

    @staticmethod
    def _find_job(tasks: dict[str, Any], item: dict[str, Any]) -> dict[str, Any] | None:
        key = "crons" if item.get("kind") == "cron" else "heartbeats"
        for job in tasks.get(key, []):
            if str(job.get("id")) == str(item.get("task_id")):
                return job
        return None

    async def _resolve_recovery_batch(
        self,
        batch: dict[str, Any],
        *,
        action: str,
        counts: dict[str, int] | None,
        runtime_map: dict[str, Any],
    ) -> dict[str, Any]:
        if batch.get("status") not in {"pending", "running"}:
            return dict(batch.get("resolution") or {})
        from orchestrator.agent_mutation import current_mutation_guard, check_current_mutation
        from orchestrator.session_store import StaleFencingToken
        tasks = self._load_tasks()
        with current_mutation_guard():
            batch["status"] = "running"
            batch["resolution_requested_at"] = time.time()
            batch["requested_action"] = action
            self._save_state()

        resolution_items: dict[str, dict[str, Any]] = {}
        executed_total = 0
        failed_total = 0
        origin_stopped = False
        missed_total = sum(int(item.get("missed_count", 1) or 1) for item in batch.get("items") or [])
        for item in batch.get("items") or []:
            task_id = str(item.get("task_id"))
            replayable = scheduler_recovery.replayable_count(item)
            requested = 0
            if action == "rerun_all":
                requested = replayable
            elif action == "rerun_selected":
                requested = max(0, int((counts or {}).get(task_id, 0)))
                requested = min(requested, replayable)

            executed = 0
            failed = 0
            job = self._find_job(tasks, item) if requested else None
            if origin_stopped:
                pass  # No further starts; final accounting retains accepted effects.
            elif requested and (
                job is None
                or not job.get("enabled", False)
                or self._job_owner_mismatch(
                    job,
                    task_kind="Scheduler recovery",
                    task_id=task_id,
                    agent_name=str(batch.get("agent") or ""),
                )
            ):
                failed = requested
            elif requested and job is not None:
                due_at = list(item.get("due_at") or [])[-requested:]
                if not due_at:
                    due_at = [float(item.get("last_due_at") or time.time())] * requested
                for due_ts in due_at:
                    try:
                        check_current_mutation()
                    except StaleFencingToken:
                        origin_stopped = True
                        break
                    scheduled_for = utc_datetime_from_epoch(float(due_ts))
                    if item.get("kind") == "heartbeat":
                        ok = await self._fire_heartbeat_job(
                            job,
                            runtime_map=runtime_map,
                            scheduled_for=scheduled_for,
                            recovery_batch_id=str(batch.get("batch_id")),
                        )
                    else:
                        ok = await self._fire_cron_job(
                            job,
                            runtime_map=runtime_map,
                            tasks=tasks,
                            now_dt=scheduled_for,
                            scheduled_for=scheduled_for,
                            recovery_batch_id=str(batch.get("batch_id")),
                        )
                    if ok:
                        executed += 1
                    else:
                        failed += 1
                    item["recovery_executed"] = int(item.get("recovery_executed", 0)) + int(ok)
                    self._save_state()
            executed_total += executed
            failed_total += failed
            resolution_items[task_id] = {
                "requested": requested,
                "executed": executed,
                "failed": failed,
                "skipped": max(0, int(item.get("missed_count", 1) or 1) - executed),
            }

        resolution = {
            "action": action,
            "executed_total": executed_total,
            "failed_total": failed_total,
            "skipped_total": max(0, missed_total - executed_total),
            "items": resolution_items,
        }
        if origin_stopped:
            resolution["reason"] = "originating_run_stopped"
        batch["resolution"] = resolution
        batch["status"] = "resolved" if not failed_total else "resolved_with_errors"
        batch["resolved_at"] = time.time()
        self._save_state()
        if origin_stopped:
            # Completion accounting must remain durable: a later caller must
            # not replay already accepted occurrences from this partial batch.
            raise StaleFencingToken("Recovery stopped with its originating Run")
        return resolution

    async def resolve_recovery_batch(
        self,
        *,
        agent_name: str,
        batch_id: str,
        action: str,
        counts: Mapping[str, int] | None,
        runtime_map: dict[str, Any],
    ) -> dict[str, Any]:
        """Resolve one exact recovery batch after the Agent interprets user intent."""

        normalized_agent = str(agent_name or "").strip()
        normalized_batch_id = str(batch_id or "").strip()
        normalized_action = str(action or "").strip().lower()
        if normalized_action not in {"rerun_all", "rerun_selected", "skip"}:
            raise ValueError(
                "action must be rerun_all, rerun_selected, or skip"
            )
        if not normalized_batch_id:
            raise ValueError("batch_id is required")

        async with self._recovery_lock:
            from orchestrator.agent_mutation import check_current_mutation
            check_current_mutation()  # The caller may have stopped while waiting for this lock.
            batch = (self.state.get("recovery_batches") or {}).get(
                normalized_batch_id
            )
            if not isinstance(batch, dict) or str(batch.get("agent") or "") != normalized_agent:
                raise KeyError("recovery batch not found for agent")

            if batch.get("status") not in {"pending", "running"}:
                return {
                    "batch_id": normalized_batch_id,
                    "agent": normalized_agent,
                    "status": str(batch.get("status") or "resolved"),
                    "state_changed": False,
                    "resolution": dict(batch.get("resolution") or {}),
                }

            items_by_id = {
                str(item.get("task_id") or ""): item
                for item in (batch.get("items") or [])
                if isinstance(item, dict) and str(item.get("task_id") or "")
            }
            normalized_counts: dict[str, int] | None = None
            if normalized_action == "rerun_selected":
                if not isinstance(counts, Mapping) or not counts:
                    raise ValueError(
                        "counts is required when action is rerun_selected"
                    )
                normalized_counts = {}
                for task_id, raw_count in counts.items():
                    normalized_task_id = str(task_id or "").strip()
                    item = items_by_id.get(normalized_task_id)
                    if item is None:
                        raise ValueError(
                            f"task {normalized_task_id!r} is not in recovery batch"
                        )
                    if isinstance(raw_count, bool) or not isinstance(raw_count, int):
                        raise ValueError(
                            f"replay count for {normalized_task_id!r} must be an integer"
                        )
                    replayable = scheduler_recovery.replayable_count(item)
                    if raw_count < 1 or raw_count > replayable:
                        raise ValueError(
                            f"replay count for {normalized_task_id!r} must be between 1 and {replayable}"
                        )
                    normalized_counts[normalized_task_id] = raw_count
            elif counts not in (None, {}):
                raise ValueError(
                    "counts is only accepted when action is rerun_selected"
                )

            resolution = await self._resolve_recovery_batch(
                batch,
                action=normalized_action,
                counts=normalized_counts,
                runtime_map=runtime_map,
            )
            result = {
                "batch_id": normalized_batch_id,
                "agent": normalized_agent,
                "status": str(batch.get("status") or "resolved"),
                "state_changed": True,
                "resolution": resolution,
            }
        await self._refresh_worker_scheduler_context()
        return result

    async def _fire_heartbeat_job(
        self,
        hb: dict,
        *,
        runtime_map: dict,
        scheduled_for: datetime | None = None,
        recovery_batch_id: str | None = None,
        request_trigger: str | None = None,
    ) -> bool:
        """Run one due heartbeat. Returns True when last_run should advance."""
        task_id = hb["id"]
        agent_name = hb["agent"]
        prompt = hb.get("prompt", "")
        action = hb.get("action", "enqueue_prompt")
        rt = runtime_map[agent_name]
        scheduler_logger.info(f"Triggering heartbeat {task_id} for {agent_name}")
        recovery_header = ""
        if scheduled_for is not None:
            recovery_header = (
                "[HASHI scheduler recovery]\n"
                "This is a missed occurrence originally due at "
                f"{self._format_job_instant(scheduled_for, hb)}.\n"
                f"Recovery batch: {recovery_batch_id or 'unknown'}\n\n"
            )
        if action.startswith("automation:"):
            automation_id = action.split(":", 1)[1]
            args = recovery_header + (hb.get("args", "") or prompt)
            return await self._run_scheduler_action(
                rt.invoke_scheduler_automation(
                    automation_id=automation_id,
                    args=args,
                    task_id=task_id,
                ),
                task_kind="Heartbeat",
                task_id=task_id,
                agent_name=agent_name,
            )
        try:
            scheduler_context = build_scheduler_request_context(
                hb,
                kind="heartbeat",
                trigger=(
                    request_trigger
                    or ("recovery" if scheduled_for is not None else "scheduled")
                ),
            )
        except ValueError as exc:
            scheduler_logger.error(
                "Heartbeat %s has invalid HER v2 effort policy: %s",
                task_id,
                exc,
            )
            return False
        if action.startswith("skill:"):
            skill_id = action.split(":", 1)[1]
            args = recovery_header + (hb.get("args", "") or prompt)
            return await self._run_scheduler_action(
                rt.invoke_scheduler_skill(
                    skill_id=skill_id,
                    args=args,
                    task_id=task_id,
                    scheduler_context=scheduler_context,
                ),
                task_kind="Heartbeat",
                task_id=task_id,
                agent_name=agent_name,
            )
        return await self._run_scheduler_action(
            rt.enqueue_request(
                chat_id=self.authorized_id,
                prompt=recovery_header + prompt,
                source="scheduler-recovery" if scheduled_for is not None else "scheduler",
                summary=f"Heartbeat Recovery [{task_id}]" if scheduled_for is not None else f"Heartbeat Task [{task_id}]",
                scheduler_context=scheduler_context,
            ),
            task_kind="Heartbeat",
            task_id=task_id,
            agent_name=agent_name,
        )

    async def _fire_cron_job(
        self,
        cron: dict,
        *,
        runtime_map: dict,
        tasks: dict,
        now_dt: datetime,
        scheduled_for: datetime | None = None,
        recovery_batch_id: str | None = None,
        request_trigger: str | None = None,
    ) -> bool:
        """Run one due cron while preserving loop and action semantics."""
        task_id = cron["id"]
        agent_name = cron["agent"]
        action = cron.get("action", "enqueue_prompt")

        loop_meta = cron.get("loop_meta")
        if loop_meta is not None:
            count = loop_meta.get("count", 0) + 1
            max_count = loop_meta.get("max", 100)
            if count > max_count:
                scheduler_logger.info(f"Loop {task_id} reached max ({max_count}). Auto-disabling.")
                cron["enabled"] = False
                loop_meta["count"] = count - 1
                loop_meta["stopped_reason"] = "max_reached"
                self._save_tasks(tasks)
                return False
            loop_meta["count"] = count
            self._save_tasks(tasks)

        scheduler_logger.info(f"Triggering cron {task_id} for {agent_name} (schedule: {_resolve_schedule(cron)})")
        rt = runtime_map[agent_name]
        recovery_header = ""
        if scheduled_for is not None:
            recovery_header = (
                "[HASHI scheduler recovery]\n"
                "This is a missed occurrence originally due at "
                f"{self._format_job_instant(scheduled_for, cron)}.\n"
                f"Recovery batch: {recovery_batch_id or 'unknown'}\n\n"
            )
        if action == "export_transcript":
            exported = rt.export_daily_transcript(now_dt)
            if not exported:
                scheduler_logger.info(f"No transcript entries to export for {agent_name}")
            return True
        if action in {"her:dream", "skill:dream"}:
            return await self._run_scheduler_action(
                rt.invoke_her_dream(
                    task_id=task_id,
                    scheduled_for=(
                        scheduled_for.astimezone(timezone.utc).isoformat(
                            timespec="minutes"
                        )
                        if scheduled_for is not None
                        else None
                    ),
                ),
                task_kind="Cron",
                task_id=task_id,
                agent_name=agent_name,
            )
        if action.startswith("automation:"):
            automation_id = action.split(":", 1)[1]
            args = recovery_header + (cron.get("args", "") or cron.get("prompt", ""))
            return await self._run_scheduler_action(
                rt.invoke_scheduler_automation(
                    automation_id=automation_id,
                    args=args,
                    task_id=task_id,
                ),
                task_kind="Cron",
                task_id=task_id,
                agent_name=agent_name,
            )
        try:
            scheduler_context = build_scheduler_request_context(
                cron,
                kind="cron",
                trigger=(
                    request_trigger
                    or ("recovery" if scheduled_for is not None else "scheduled")
                ),
            )
        except ValueError as exc:
            scheduler_logger.error(
                "Cron %s has invalid HER v2 effort policy: %s",
                task_id,
                exc,
            )
            return False
        if action.startswith("skill:"):
            skill_id = action.split(":", 1)[1]
            args = recovery_header + (cron.get("args", "") or cron.get("prompt", ""))
            return await self._run_scheduler_action(
                rt.invoke_scheduler_skill(
                    skill_id=skill_id,
                    args=args,
                    task_id=task_id,
                    scheduler_context=scheduler_context,
                ),
                task_kind="Cron",
                task_id=task_id,
                agent_name=agent_name,
            )

        prompt = cron.get("prompt", "")
        if not prompt or not prompt.strip():
            scheduler_logger.error(f"Cron {task_id} for {agent_name} has an empty prompt. Skipping.")
            return False
        scheduler_logger.info(
            "Cron %s dispatching through owning agent runtime %s "
            "(backend=%s, access_scope=%s).",
            task_id,
            agent_name,
            getattr(getattr(rt, "config", None), "active_backend", "unknown"),
            getattr(getattr(rt, "config", None), "access_scope", "unknown"),
        )
        return await self._run_scheduler_action(
            rt.enqueue_request(
                chat_id=self.authorized_id,
                prompt=recovery_header + prompt,
                source="scheduler-recovery" if scheduled_for is not None else "scheduler",
                summary=f"Cron Recovery [{task_id}]" if scheduled_for is not None else f"Cron Task [{task_id}]",
                scheduler_context=scheduler_context,
            ),
            task_kind="Cron",
            task_id=task_id,
            agent_name=agent_name,
        )

    async def _run_auxiliary_pass(
        self,
        runtime_map: Mapping[str, Any],
        now_dt: datetime,
        *,
        lease_held: bool,
    ) -> None:
        for rt in runtime_map.values():
            handler = getattr(rt, "process_parked_topic_followups", None)
            if handler is None:
                continue
            try:
                await asyncio.wait_for(
                    handler(now_dt), timeout=PARKED_FOLLOWUP_TIMEOUT_S
                )
            except asyncio.TimeoutError:
                scheduler_logger.error(
                    f"Parked-topic follow-up for {rt.name} timed out after {PARKED_FOLLOWUP_TIMEOUT_S}s; scheduler will continue."
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                scheduler_logger.error(
                    f"Parked-topic follow-up for {rt.name} failed: {exc}",
                    exc_info=True,
                )
        try:
            superloop_stats = advance_superloops_once(
                self.tasks_path.parent / "superloops",
                lease_store=None if lease_held else self.enterprise_lease_store,
                lease_name=self.enterprise_lease_name,
                lease_holder=self.enterprise_lease_holder,
                lease_ttl_seconds=self.enterprise_lease_ttl_seconds,
            )
            if superloop_stats.get("waits_satisfied") or superloop_stats.get(
                "loops_advanced"
            ):
                scheduler_logger.info(
                    "Superloop tick: checked=%s waits_satisfied=%s loops_advanced=%s",
                    superloop_stats.get("loops_checked", 0),
                    superloop_stats.get("waits_satisfied", 0),
                    superloop_stats.get("loops_advanced", 0),
                )
        except Exception as exc:
            scheduler_logger.error(
                f"Superloop scheduler tick failed: {exc}", exc_info=True
            )

    async def run(self):
        scheduler_logger.info("Task Scheduler started%s.", " (croniter available)" if HAS_CRONITER else " (croniter NOT available, fallback mode)")
        while True:
            if getattr(self.orchestrator, "_handoff_draining", False):
                await asyncio.sleep(0.1)
                continue
            lease_held = False
            tasks: Mapping[str, Any] | None = None
            try:
                tasks = self._load_tasks()
                now = time.time()
                now_dt = datetime.now(timezone.utc)
                scheduled_due = self._scheduled_work_due(
                    tasks, now=now, now_dt=now_dt
                )
                auxiliary_due = now >= self._next_auxiliary_scan_at
                if not scheduled_due:
                    if auxiliary_due:
                        if self.enterprise_lease_store is not None:
                            lease_held = self._acquire_enterprise_scheduler_lease()
                        if self.enterprise_lease_store is None or lease_held:
                            await self._run_auxiliary_pass(
                                self._runtime_map(), now_dt, lease_held=lease_held
                            )
                            self._next_auxiliary_scan_at = (
                                time.time() + SCHEDULER_AUXILIARY_RECHECK_SECONDS
                            )
                        else:
                            self._next_auxiliary_scan_at = (
                                time.time() + SCHEDULER_DUE_RETRY_SECONDS
                            )
                    await self._wait_for_work(tasks)
                    continue

                if self.enterprise_lease_store is not None:
                    lease_held = self._acquire_enterprise_scheduler_lease()
                    if not lease_held:
                        await asyncio.sleep(15)
                        continue

                state_changed = False

                # During the first successful pass, collect all previously-run
                # jobs that became due while HASHI was unavailable. Cron and
                # heartbeat candidates share this collection so each agent gets
                # one recovery decision instead of one prompt per job.
                runtime_map = self._runtime_map()
                await self._retry_pending_recovery_notices(runtime_map, now_ts=now)
                recovery_jobs_by_agent: dict[str, list[dict]] = {}
                for hb in tasks.get("heartbeats", []):
                    if not hb.get("enabled", False):
                        continue
                    task_id = hb["id"]
                    agent_name = hb["agent"]
                    interval = hb["interval_seconds"]
                    prompt = hb.get("prompt", "")
                    action = hb.get("action", "enqueue_prompt")

                    if agent_name not in runtime_map:
                        continue
                    if action == "enqueue_prompt" and (not prompt or not prompt.strip()):
                        scheduler_logger.error(
                            f"Heartbeat {task_id} for {agent_name} has an empty prompt. Skipping."
                        )
                        continue

                    last_run = self.state["heartbeats"].get(task_id, 0)
                    if now - last_run < interval:
                        continue
                    if self._job_owner_mismatch(hb, task_kind="Heartbeat", task_id=task_id, agent_name=agent_name):
                        self.state["heartbeats"][task_id] = now
                        state_changed = True
                        continue
                    if self._startup_recovery_pending and last_run:
                        occurrences = scheduler_recovery.collect_heartbeat_occurrences(
                            float(last_run),
                            int(interval),
                            now,
                        )
                        recovery_jobs_by_agent.setdefault(agent_name, []).append(
                            {
                                "job": hb,
                                "task_id": task_id,
                                "kind": "heartbeat",
                                "interval_seconds": interval,
                                **occurrences,
                                "requires_prompt": False,
                            }
                        )
                        continue
                    ok = await self._fire_heartbeat_job(hb, runtime_map=runtime_map)
                    if ok:
                        self.state["heartbeats"][task_id] = now
                        state_changed = True

                # Process nudges (idle-bound continuation prompts)
                for nudge in tasks.get("nudges", []):
                    if not nudge.get("enabled", False):
                        continue
                    task_id = nudge["id"]
                    agent_name = nudge["agent"]
                    interval = int(nudge.get("interval_seconds") or 60)
                    prompt = nudge.get("prompt", "")

                    if agent_name not in runtime_map:
                        continue
                    if not prompt or not prompt.strip():
                        scheduler_logger.error(
                            f"Nudge {task_id} for {agent_name} has an empty prompt. Skipping."
                        )
                        continue

                    last_run = self.state.setdefault("nudges", {}).get(task_id, 0)
                    if now - last_run < interval:
                        continue

                    if self._job_owner_mismatch(nudge, task_kind="Nudge", task_id=task_id, agent_name=agent_name):
                        self.state["nudges"][task_id] = now
                        state_changed = True
                        continue

                    rt = runtime_map[agent_name]
                    if self._nudge_lease_is_active(
                        task_id,
                        agent_name=agent_name,
                        runtime=rt,
                    ):
                        scheduler_logger.info(
                            "Skipping nudge %s for %s: invocation lease active.",
                            task_id,
                            agent_name,
                        )
                        self.state["nudges"][task_id] = now
                        state_changed = True
                        continue
                    if _runtime_busy(rt) or await self._agent_has_managed_background_work(
                        agent_name
                    ):
                        scheduler_logger.info(f"Skipping nudge {task_id} for {agent_name}: runtime busy.")
                        self.state["nudges"][task_id] = now
                        state_changed = True
                        continue

                    meta = nudge.setdefault("nudge_meta", {})
                    count = int(meta.get("count", 0)) + 1
                    max_count = int(meta.get("max", 0) or 0)
                    if max_count > 0 and count > max_count:
                        scheduler_logger.info("Nudge %s reached max (%s). Auto-disabling.", task_id, max_count)
                        nudge["enabled"] = False
                        meta["count"] = count - 1
                        meta["stopped_reason"] = "max_reached"
                        self._save_tasks(tasks)
                        self.state["nudges"][task_id] = now
                        state_changed = True
                        continue

                    scheduler_logger.info(f"Triggering nudge {task_id} for {agent_name}")
                    invocation_id = f"nudge-{uuid4().hex[:16]}"
                    agent_stop_epoch = self.stop_fences.current(agent_name).epoch
                    lease = {
                        "invocation_id": invocation_id,
                        "agent": agent_name,
                        "request_id": "",
                        "agent_stop_epoch": agent_stop_epoch,
                        "acquired_at": now,
                    }
                    self._nudge_leases()[task_id] = lease
                    self._save_state()
                    try:
                        request_id = await rt.enqueue_request(
                            chat_id=self.authorized_id,
                            prompt=prompt,
                            source="scheduler",
                            summary=f"Nudge Task [{task_id}]",
                            scheduler_context={
                                "kind": "nudge",
                                "task_id": task_id,
                                "trigger": "scheduled",
                            },
                            request_metadata={
                                "origin_kind": "nudge",
                                "origin_id": task_id,
                                "root_run_id": invocation_id,
                                "agent_stop_epoch": agent_stop_epoch,
                            },
                        )
                    except BaseException:
                        self._release_nudge_lease(
                            task_id,
                            invocation_id=invocation_id,
                        )
                        raise
                    if request_id:
                        lease["request_id"] = str(request_id)
                        self._save_state()
                        self._register_nudge_completion_listener(
                            rt,
                            task_id,
                            request_id,
                            invocation_id=invocation_id,
                            agent_stop_epoch=agent_stop_epoch,
                        )
                    else:
                        self._release_nudge_lease(
                            task_id,
                            invocation_id=invocation_id,
                        )
                    meta["count"] = count
                    self._save_tasks(tasks)
                    self.state["nudges"][task_id] = now
                    state_changed = True

                # Process crons (upgraded — cron expression support). Startup
                # catch-up candidates join heartbeat candidates in the same
                # per-agent recovery batch. Outside startup, the historical
                # stale-miss threshold still produces a single-job notice.
                for cron in tasks.get("crons", []):
                    if not cron.get("enabled", False):
                        continue
                    task_id = cron["id"]
                    agent_name = cron["agent"]

                    if agent_name not in runtime_map:
                        continue

                    schedule = _resolve_schedule(cron)
                    if not schedule:
                        scheduler_logger.error(f"Cron {task_id} has no 'schedule' or 'time' field. Skipping.")
                        continue

                    timezone_name = self._job_timezone_name(cron)
                    last_run_ts = self._get_cron_last_run(
                        task_id,
                        timezone_name=timezone_name,
                    )

                    # Seed new cron jobs: record current time so they fire at the
                    # next scheduled boundary instead of never (see _should_fire
                    # which treats last_run_ts=0 as now_dt, causing get_next to
                    # always return future).
                    if last_run_ts == 0:
                        scheduler_logger.info(f"Seeding new cron {task_id} for {agent_name} — will fire at next scheduled boundary.")
                        self.state["crons"][task_id] = now
                        state_changed = True
                        continue

                    cron_now = now_dt.astimezone(timezone_for_name(timezone_name))
                    missed_by = _should_fire(schedule, last_run_ts, cron_now)
                    if missed_by is None:
                        continue
                    if self._job_owner_mismatch(cron, task_kind="Cron", task_id=task_id, agent_name=agent_name):
                        self.state["crons"][task_id] = now
                        state_changed = True
                        continue

                    requires_prompt = missed_by > CRON_CATCHUP_THRESHOLD_S
                    if self._startup_recovery_pending or requires_prompt:
                        occurrences = scheduler_recovery.collect_cron_occurrences(
                            schedule,
                            last_run_ts,
                            cron_now,
                            croniter_cls=croniter if HAS_CRONITER else None,
                            fallback_missed_by_seconds=missed_by,
                            timezone_name=timezone_name,
                        )
                        scheduler_logger.info(
                            "Cron %s for %s is a recovery candidate (%s missed occurrence(s), first missed by %sm).",
                            task_id,
                            agent_name,
                            occurrences.get("missed_count", 1),
                            int(missed_by // 60),
                        )
                        recovery_jobs_by_agent.setdefault(agent_name, []).append(
                            {
                                "job": cron,
                                "task_id": task_id,
                                "kind": "cron",
                                "schedule": schedule,
                                **occurrences,
                                "requires_prompt": requires_prompt,
                            }
                        )
                        continue

                    await self._fire_cron_job(
                        cron,
                        runtime_map=runtime_map,
                        tasks=tasks,
                        now_dt=cron_now,
                    )
                    # Cron state advances even when execution fails so the next
                    # tick does not repeatedly fire the same scheduled boundary.
                    self.state["crons"][task_id] = now
                    state_changed = True

                for agent_name, missed_items in recovery_jobs_by_agent.items():
                    # Preserve historical behaviour when only one recent job was
                    # due: heartbeat and recent cron catch-up still auto-run.
                    if len(missed_items) == 1 and not missed_items[0]["requires_prompt"]:
                        item = missed_items[0]
                        if item["kind"] == "heartbeat":
                            ok = await self._fire_heartbeat_job(
                                item["job"],
                                runtime_map=runtime_map,
                                request_trigger="recovery",
                            )
                            if ok:
                                self.state["heartbeats"][item["task_id"]] = now
                                state_changed = True
                        else:
                            await self._fire_cron_job(
                                item["job"],
                                runtime_map=runtime_map,
                                tasks=tasks,
                                now_dt=now_dt,
                                request_trigger="recovery",
                            )
                            self.state["crons"][item["task_id"]] = now
                            state_changed = True
                        continue

                    scheduler_logger.info(
                        "Scheduler recovery batch for %s: %s missed job(s); notifying once.",
                        agent_name,
                        len(missed_items),
                    )
                    recovery_batch = await self._notify_missed_jobs_grouped(
                        runtime_map=runtime_map,
                        agent_name=agent_name,
                        items=missed_items,
                    )
                    for item in missed_items:
                        task_id = item["task_id"]
                        if item["kind"] == "heartbeat":
                            self.state["missed_heartbeats"][task_id] = {
                                "agent": agent_name,
                                "interval_seconds": item.get("interval_seconds"),
                                "missed_by_seconds": item.get("missed_by_seconds"),
                                "missed_count": item.get("missed_count", 1),
                                "first_due_at": item.get("first_due_at"),
                                "last_due_at": item.get("last_due_at"),
                                "recovery_batch_id": recovery_batch.get("batch_id") if recovery_batch else None,
                                "noticed_at": now,
                            }
                            self.state["heartbeats"][task_id] = now
                        else:
                            self.state["missed_crons"][task_id] = {
                                "agent": agent_name,
                                "schedule": item.get("schedule"),
                                "missed_by_seconds": item.get("missed_by_seconds"),
                                "missed_count": item.get("missed_count", 1),
                                "first_due_at": item.get("first_due_at"),
                                "last_due_at": item.get("last_due_at"),
                                "recovery_batch_id": recovery_batch.get("batch_id") if recovery_batch else None,
                                "noticed_at": now,
                            }
                            self.state["crons"][task_id] = now
                        state_changed = True

                self._startup_recovery_pending = False

                # Delayed user messages are a FUTURE layer of the normal
                # request queue. They intentionally do not participate in
                # cron/heartbeat recovery and are appended only when due.
                await self.dispatch_due_delayed_messages(runtime_map, now_ts=now)

                if auxiliary_due:
                    await self._run_auxiliary_pass(
                        runtime_map, now_dt, lease_held=lease_held
                    )
                    self._next_auxiliary_scan_at = (
                        time.time() + SCHEDULER_AUXILIARY_RECHECK_SECONDS
                    )

                if state_changed:
                    self._save_state()
                retry_now = time.time()
                remaining_due = self._next_scheduled_deadline(
                    tasks,
                    now=retry_now,
                    now_dt=datetime.now(timezone.utc),
                )
                self._scheduled_retry_not_before = (
                    retry_now + SCHEDULER_DUE_RETRY_SECONDS
                    if remaining_due is not None and remaining_due <= retry_now
                    else 0.0
                )

            except Exception as e:
                self._scheduled_retry_not_before = (
                    time.time() + SCHEDULER_DUE_RETRY_SECONDS
                )
                scheduler_logger.error(f"Scheduler error: {e}")
            finally:
                if lease_held:
                    self._release_enterprise_scheduler_lease()

            if tasks is not None:
                await self._wait_for_work(tasks)
            else:
                await asyncio.sleep(1)
# HASHI-Fingerprint: hfp_26c20bac63b84b01901791e953cd04fe
