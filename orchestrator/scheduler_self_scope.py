"""Self-scope cancellation policy for Agent-created Scheduler heartbeats.

An Agent that creates a heartbeat as scratch state (a CI watch, a poll loop, a
wait for an external result) must be able to close it again.  Deleting an
arbitrary Scheduler task still needs a trusted PAO owner decision, so the two
cases are separated by an explicit policy instead of being merged into one
gate:

``normal`` (default)
    Deleting *this Agent's own* heartbeat skips the owner decision.  The
    deletion revision snapshot, the active Run binding, the audit record and
    the per-Agent rate limit all still apply.  This is the default because an
    Agent that cannot close its own scratch heartbeat accumulates empty wake-ups
    forever; the scope is narrow enough (``kind=heartbeat``, exact owner match,
    ``created_via`` provenance, tool-credential binding) that it grants
    nothing beyond that case.

Provenance matters: the persisted ``agent`` field only says whose task it is,
and the management API writes that same field when an operator creates a
heartbeat *for* an Agent.  Self-scope therefore also requires
``created_via == agent_tool_gateway``, which only the Agent tool gateway can
write.  Heartbeats created by an operator, or persisted before this marker
existed, keep the owner-decision path.

``restricted``
    The pre-fix behaviour: an owner decision is required even for the Agent's
    own heartbeat.  Set it per instance (``scheduler.self_heartbeat_cancel``)
    or per Agent (``extra.scheduler.self_heartbeat_cancel``) to lock down an
    instance.

Nothing here widens access beyond ``kind=heartbeat`` with an exactly matching
``owner_agent``.  Cron and nudge jobs, other Agents' jobs and cross-Agent
targets keep the owner decision in both modes.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Iterable, Mapping

SELF_HEARTBEAT_CANCEL_NORMAL = "normal"
SELF_HEARTBEAT_CANCEL_RESTRICTED = "restricted"
SELF_HEARTBEAT_CANCEL_MODES = (SELF_HEARTBEAT_CANCEL_NORMAL, SELF_HEARTBEAT_CANCEL_RESTRICTED)
DEFAULT_SELF_HEARTBEAT_CANCEL_MODE = SELF_HEARTBEAT_CANCEL_NORMAL

CONFIG_KEY = "self_heartbeat_cancel"

SOURCE_AGENT = "agent"
SOURCE_INSTANCE = "instance"
SOURCE_DEFAULT = "default"
SOURCE_AGENT_INVALID = "agent_invalid"
SOURCE_INSTANCE_INVALID = "instance_invalid"

#: Provenance written by the Agent tool gateway only.  An operator creating a
#: heartbeat through the management API gets ``CREATED_VIA_MANAGEMENT`` even
#: though the persisted ``agent`` field is the same, so that field alone can
#: never be read as "the Agent created this".
CREATED_VIA_AGENT_TOOL_GATEWAY = "agent_tool_gateway"
CREATED_VIA_MANAGEMENT = "management"
CREATED_VIA_FIELD = "created_via"


def _declared_mode(container: Any) -> Any:
    """Read ``self_heartbeat_cancel`` from a free-form config mapping."""
    if isinstance(container, Mapping):
        return container.get(CONFIG_KEY)
    return None


def normalize_mode(value: Any) -> str | None:
    """Return a canonical mode name, or ``None`` when the value is not one."""
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if text in SELF_HEARTBEAT_CANCEL_MODES:
        return text
    return None


def resolve_policy(*, agent_extra: Any, instance_scheduler: Any) -> tuple[str, str]:
    """Resolve the effective mode and where it came from.

    The Agent-level declaration wins over the instance-level one.  An
    unrecognised value never widens the behaviour: a typo falls back to
    ``restricted`` (not to the default) and the source keeps the invalid marker
    so the audit record shows why.
    """
    agent_section = agent_extra.get("scheduler") if isinstance(agent_extra, Mapping) else None
    agent_declared = _declared_mode(agent_section)
    if agent_declared is not None:
        mode = normalize_mode(agent_declared)
        if mode is None:
            return SELF_HEARTBEAT_CANCEL_RESTRICTED, SOURCE_AGENT_INVALID
        return mode, SOURCE_AGENT
    instance_declared = _declared_mode(instance_scheduler)
    if instance_declared is not None:
        mode = normalize_mode(instance_declared)
        if mode is None:
            return SELF_HEARTBEAT_CANCEL_RESTRICTED, SOURCE_INSTANCE_INVALID
        return mode, SOURCE_INSTANCE
    return DEFAULT_SELF_HEARTBEAT_CANCEL_MODE, SOURCE_DEFAULT


def self_scope_applies(
    *,
    kind: str,
    caller_agent: str,
    job_owner: str,
    mode: str,
    created_via: str = "",
) -> bool:
    """True only for a heartbeat this Agent created and still owns.

    ``created_via`` is the persisted provenance written at creation time.  An
    empty or unknown value means "source unknown" (operator-created, or a task
    persisted before the marker existed) and always keeps the owner decision.
    """
    if mode != SELF_HEARTBEAT_CANCEL_NORMAL:
        return False
    if (kind or "").strip().lower() != "heartbeat":
        return False
    if (created_via or "").strip().casefold() != CREATED_VIA_AGENT_TOOL_GATEWAY:
        return False
    caller = (caller_agent or "").strip()
    owner = (job_owner or "").strip()
    if not caller or not owner:
        return False
    return caller.casefold() == owner.casefold()


class SelfScopeDeleteLimiter:
    """Bound how often one Agent may self-close the same heartbeat.

    Deletion is not a loop, so a legitimate ``create -> close`` cycle never
    trips this.  It exists so a broken Agent cannot spin on
    ``create -> delete`` and flood the audit trail.
    """

    def __init__(
        self,
        *,
        limit: int = 6,
        window_seconds: float = 60.0,
        max_keys: int = 256,
        clock: Any = None,
    ) -> None:
        self._limit = max(1, int(limit))
        self._window = max(1.0, float(window_seconds))
        self._max_keys = max(1, int(max_keys))
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._events: dict[str, list[float]] = {}

    def allow(self, *parts: str) -> bool:
        key = "\x1f".join(str(part or "") for part in parts).casefold()
        now = float(self._clock())
        with self._lock:
            seen = [stamp for stamp in self._events.get(key, ()) if now - stamp < self._window]
            if len(seen) >= self._limit:
                self._events[key] = seen
                return False
            seen.append(now)
            self._events[key] = seen
            if len(self._events) > self._max_keys:
                self._evict_locked()
        return True

    def reset(self) -> None:
        with self._lock:
            self._events.clear()

    def _evict_locked(self) -> None:
        while len(self._events) > self._max_keys:
            oldest = min(self._events, key=lambda key: self._events[key][-1] if self._events[key] else 0.0)
            del self._events[oldest]


def modes_for_documentation() -> Iterable[str]:
    return SELF_HEARTBEAT_CANCEL_MODES
