"""Hold one Remote session's route between the LAN and the Exchange relay.

``remote.relay_route`` decides what a single sample justifies. This module keeps
that decision across samples, refuses a relay the peer cannot serve, and publishes
the projection Workbench shows.

The relay frames themselves (``encrypted_relay_v1``) belong to the Exchange
service. Until a paired peer advertises that protocol this side stays on the LAN
instead of inventing a wire format the other end may not speak.
"""

from __future__ import annotations

import os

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
    return any(
        isinstance(item, str) and item.strip() in relay_route.RELAY_PROTOCOL_ALIASES
        for item in candidates
    )


def relay_admission(*, sessions: int, frame_bytes: int = 0, queued: int = 0) -> dict[str, Any]:
    """The shared relay budget (64 KiB / 32 queued / 8 sessions), one call site."""
    return relay_route.relay_admission(sessions=sessions, frame_bytes=frame_bytes, queued=queued)


RELAY_TOKEN_ENV = "HASHI_RELAY_TOKEN"


def configured_relay_token() -> str | None:
    """The relay credential from the instance environment, or None.

    Remote relay authorisation is independent of the HChat credential: an
    installation that has not provisioned one cannot select the relay, which
    is the fail-closed direction.
    """
    value = str(os.environ.get(RELAY_TOKEN_ENV, "") or "").strip()
    return value or None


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
        capabilities: Any = (),
        relay_token: str | None = None,
        hchat_token: str | None = None,
        sessions: int = 0,
        frame_bytes: int = 0,
        queued: int = 0,
    ) -> dict[str, Any]:
        """Fold one sample into the route and return the decision.

        The relay is admitted only on positive evidence: the peer has to
        advertise ``RELAY_PROTOCOL`` and the relay credential has to exist and
        differ from the HChat token. A missing piece is a refusal here, never a
        default, so a bare health sample cannot put the session on a relay the
        peer is unable to serve or the operator did not authorise.
        """
        problems: list[str] = []
        problem: str | None = None
        if not capability_advertised(capabilities):
            problem = PROBLEM_RELAY_UNSUPPORTED
        elif (blocked := relay_authorization(relay_token, hchat_token)) is not None:
            problem = blocked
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
        # The decision and the Workbench-facing projection are one shape: a peer
        # needs its route, its relay health, its quality and its budgets together,
        # and two parallel dictionaries would drift.
        return {**self.projection(), "problems": list(problems)}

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


# -- per-peer wiring -------------------------------------------------------

_COORDINATORS: dict[str, RouteCoordinator] = {}
_PEER_EVIDENCE: dict[str, dict[str, Any]] = {}


def coordinator_for(peer: str) -> RouteCoordinator:
    """The coordinator that belongs to one peer; peers never share a route."""
    key = str(peer or "")
    coordinator = _COORDINATORS.get(key)
    if coordinator is None:
        coordinator = RouteCoordinator()
        _COORDINATORS[key] = coordinator
    return coordinator


def register_peer_relay_evidence(
    peer: str,
    *,
    capabilities: Any = (),
    relay_token: str | None = None,
    hchat_token: str | None = None,
) -> None:
    """Record what a peer advertised and which credential serves its relay.

    The Exchange client calls this when a peer announces its protocols. Until
    it does, every sample refuses the relay: an unannounced capability is not
    an assumed one.
    """
    _PEER_EVIDENCE[str(peer or "")] = {
        "capabilities": tuple(capabilities or ()),
        "relay_token": relay_token,
        "hchat_token": hchat_token,
    }


_UNSET = object()


def observe_peer(
    peer: str,
    *,
    lan_state: Any,
    relay_state: Any = _UNSET,
    sessions: int = 0,
    frame_bytes: int = 0,
    queued: int = 0,
    capabilities: Any = _UNSET,
    relay_token: Any = _UNSET,
    hchat_token: Any = _UNSET,
) -> dict[str, Any]:
    """Feed one LAN sample for one peer and record its route decision.

    Relay evidence comes from the peer itself (``register_peer_relay_evidence``)
    or from the caller. When neither exists the relay is refused inside the one
    decision entry, so a missing capability or credential never degrades into
    "relay is assumed available".
    """
    evidence = _PEER_EVIDENCE.get(str(peer or ""), {})
    caps = evidence.get("capabilities", ()) if capabilities is _UNSET else capabilities
    relay = evidence.get("relay_token") if relay_token is _UNSET else relay_token
    hchat = evidence.get("hchat_token") if hchat_token is _UNSET else hchat_token
    # An absent relay sample is unknown, never healthy: capability and a
    # credential prove the relay *could* be used, not that it is up now.
    if relay_state is _UNSET or relay_state is None:
        relay_state = "unknown"

    return coordinator_for(peer).observe(
        lan_state=lan_state,
        relay_state=relay_state,
        capabilities=tuple(caps or ()),
        relay_token=relay,
        hchat_token=hchat,
        sessions=sessions,
        frame_bytes=frame_bytes,
        queued=queued,
    )

def peer_route(peer: str) -> dict[str, Any] | None:
    """The current projection for one peer, or ``None`` before its first sample."""
    coordinator = _COORDINATORS.get(str(peer or ""))
    return coordinator.projection() if coordinator is not None else None


def note_peer_disconnect(peer: str, kind: str = "socket") -> None:
    coordinator_for(peer).note_disconnect(kind)


def note_peer_reconnect(peer: str) -> None:
    coordinator_for(peer).note_reconnect()
