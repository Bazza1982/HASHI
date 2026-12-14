"""Hold one Remote session's route between the LAN and the Exchange relay.

``remote.relay_route`` decides what a single sample justifies. This module keeps
that decision across samples, refuses a relay the peer cannot serve, and publishes
the projection Workbench shows.

The relay frames themselves (``encrypted_relay_v1``) belong to the Exchange
service. Until a paired peer advertises that protocol this side stays on the LAN
instead of inventing a wire format the other end may not speak.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Iterable, Mapping

from . import relay_route

SCHEMA_VERSION = 1

RELAY_PROTOCOL = "encrypted_relay_v1"

PROBLEM_RELAY_UNSUPPORTED = "relay_protocol_unsupported"
PROBLEM_RELAY_TOKEN_REQUIRED = "relay_token_required"
PROBLEM_RELAY_TOKEN_SHARED = "relay_token_shared_with_hchat"

__all__ = [
    "SCHEMA_VERSION",
    "RELAY_PROTOCOL",
    "PROBLEM_RELAY_UNSUPPORTED",
    "PROBLEM_RELAY_TOKEN_REQUIRED",
    "PROBLEM_RELAY_TOKEN_SHARED",
    "RouteCoordinator",
    "capability_advertised",
    "relay_admission",
    "relay_authorization",
]


def relay_authorization(relay_token: str | None, hchat_token: str | None) -> str | None:
    """Answer what stops this relay token, or ``None`` when it may be used.

    Relaying Remote bytes through the chat authority would widen HChat's grant,
    so a relay token that is the HChat token is refused rather than honoured.
    """
    token = (relay_token or "").strip()
    if not token:
        return PROBLEM_RELAY_TOKEN_REQUIRED
    chat = (hchat_token or "").strip()
    if chat and token == chat:
        return PROBLEM_RELAY_TOKEN_SHARED
    return None


def capability_advertised(capabilities: Any) -> bool:
    """True only when the peer names the relay protocol explicitly."""
    if isinstance(capabilities, Mapping):
        candidates: Iterable[Any] = list(capabilities.keys())
    elif isinstance(capabilities, (list, tuple, set, frozenset)):
        candidates = list(capabilities)
    else:
        return False
    return any(isinstance(item, str) and item.strip() == RELAY_PROTOCOL for item in candidates)


def relay_admission(*, sessions: int, frame_bytes: int = 0, queued: int = 0) -> dict[str, Any]:
    """The shared relay budget (64 KiB / 32 queued / 8 sessions), one call site."""
    return relay_route.relay_admission(sessions=sessions, frame_bytes=frame_bytes, queued=queued)


class RouteCoordinator:
    """One Remote session's route, kept between samples."""

    def __init__(
        self,
        *,
        required_samples: int = relay_route.LAN_SWITCH_BACK_SAMPLES,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._required = max(1, int(required_samples))
        self._clock = clock
        self._route = relay_route.DIRECT
        self._streak = 0
        self._reason = relay_route.REASON_DIRECT_OK
        self._pending = False
        self._remaining = 0
        self._switches = 0
        self._switched_at = self._clock()
        self._degraded = False
        self._disconnects = 0
        self._problems: list[str] = []
        self._lan = "unknown"
        self._relay = "unknown"
        self._sessions = 0

    # -- inputs ---------------------------------------------------------
    def observe(
        self,
        *,
        lan_state: Any,
        relay_state: Any,
        relay_capable: bool = True,
        relay_problem: str | None = None,
        sessions: int = 0,
        frame_bytes: int = 0,
        queued: int = 0,
    ) -> dict[str, Any]:
        """Fold one sample into the route and return the decision."""
        problems: list[str] = []
        problem = relay_problem
        if problem is None and not relay_capable:
            problem = PROBLEM_RELAY_UNSUPPORTED
        if problem is None:
            budget = relay_admission(sessions=sessions, frame_bytes=frame_bytes, queued=queued)
            if not budget.get("admitted"):
                problem = str(budget.get("reason") or relay_route.REASON_RELAY_SESSIONS)
            else:
                sessions = max(0, int(sessions))
        if problem is not None:
            problems.append(problem)

        usable_relay = relay_state if problem is None else "unavailable"
        lan_healthy = relay_route._healthy(lan_state)
        self._streak = self._streak + 1 if lan_healthy else 0

        decision = relay_route.select_route(
            direct_state=lan_state,
            relay_state=usable_relay,
            current=self._route,
            lan_ok_streak=self._streak,
            switch_back_samples=self._required,
        )
        route = str(decision.get("route") or relay_route.NO_ROUTE)
        reason = str(decision.get("reason") or "")
        if route == relay_route.NO_ROUTE and problem is not None:
            reason = problem
        if route != self._route:
            self._switches += 1
            self._switched_at = self._clock()

        self._route = route
        self._reason = reason
        self._pending = bool(decision.get("switch_back_pending"))
        self._remaining = int(decision.get("samples_remaining") or 0)
        self._problems = problems
        self._lan = lan_state
        self._relay = usable_relay
        self._sessions = max(0, int(sessions))
        return {
            "route": route,
            "reason": reason,
            "switch_back_pending": self._pending,
            "samples_remaining": self._remaining,
            "problems": list(problems),
        }

    def note_disconnect(self, kind: str = "socket") -> None:
        """A lost socket degrades the session; the next sample decides again."""
        self._degraded = True
        self._disconnects += 1
        self._streak = 0
        self._reason = f"disconnected:{kind}" if kind else "disconnected"

    def note_reconnect(self) -> None:
        self._degraded = False

    # -- output ---------------------------------------------------------
    def projection(self) -> dict[str, Any]:
        """The Workbench-facing view: route, switch-back state, quality, reason."""
        return {
            "schema_version": SCHEMA_VERSION,
            "protocol": RELAY_PROTOCOL,
            "route": self._route,
            "switch_back_pending": self._pending,
            "samples_remaining": self._remaining,
            "reason": self._reason,
            "quality": "degraded" if self._degraded else "nominal",
            "disconnects": self._disconnects,
            "switches": self._switches,
            "last_switch_at": round(float(self._switched_at), 3),
            "lan_state": self._lan,
            "relay_state": self._relay,
            "relay": {
                "protocol": RELAY_PROTOCOL,
                "sessions": self._sessions,
                "session_budget": relay_route.MAX_RELAY_SESSIONS,
                "frame_budget": relay_route.MAX_RELAY_FRAME_BYTES,
                "queue_budget": relay_route.MAX_RELAY_QUEUE,
            },
            "problems": list(self._problems),
        }

    def attach(self, summary: Mapping[str, Any]) -> dict[str, Any]:
        """Merge the route into the peer-connectivity summary without dropping it."""
        return {**dict(summary), "route": self.projection()}
