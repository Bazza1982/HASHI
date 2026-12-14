"""
Route selection between a direct LAN path and the Exchange relay.

A Workbench session reaches a paired instance over whichever path is available.
The LAN path is always preferred because it never leaves the local network; the
Exchange relay exists so the same session keeps working from another network.
Nothing here decides *how* a path is established (``remote/peer/lan.py`` and
``remote/exchange_transport.py`` own that) — this module owns only the judgement:
which path a session should use now, when it may fall back, and when it may come
back, plus the relay resource ceiling that keeps one instance from crowding out
the shared relay.

Two properties matter more than throughput:

* A session that already runs over the relay must not be dragged back to the LAN
  on a single optimistic sample; a flapping Wi-Fi shows ``ok`` for one probe all
  the time. ``LAN_SWITCH_BACK_SAMPLES`` consecutive healthy samples are required.
* Failing over is immediate. Waiting for confirmation while the user's only path
  is gone is worse than moving early.

Reason codes are stable strings so callers and diagnostics can report them
without parsing prose.
"""

from __future__ import annotations

from typing import Any

SCHEMA_VERSION = 1

DIRECT = "local_direct"
RELAY = "exchange_relay"
NO_ROUTE = "none"

#: Consecutive healthy LAN samples required before a relay session moves back.
LAN_SWITCH_BACK_SAMPLES = 2

#: Relay ceiling. Sized for the shared relay rather than one instance: a single
#: instance may hold a handful of sessions, may not push a frame larger than the
#: Exchange wire limit, and may not build a backlog that starves other instances.
MAX_RELAY_SESSIONS = 8
MAX_RELAY_FRAME_BYTES = 65536
MAX_RELAY_QUEUE = 32

REASON_DIRECT_OK = "lan_direct_ok"
REASON_RELAY_FALLBACK = "lan_unavailable_relay_fallback"
REASON_ALREADY_RELAY = "relay_held_for_stability"
REASON_SWITCH_BACK = "lan_recovered_switch_back"
REASON_NO_PATH = "no_path_available"

REASON_RELAY_SESSIONS = "relay_session_budget"
REASON_RELAY_FRAME = "relay_frame_budget"
REASON_RELAY_BACKLOG = "relay_backlog_budget"

#: The capability the Exchange server actually advertises for opaque relay
#: streams (hashi_exchange docs/RELAY_STREAM_V1.md). The pre-server spelling
#: in relay_session.RELAY_PROTOCOL stays accepted as an alias, so a peer that
#: negotiated it keeps working instead of silently losing relay support.
RELAY_PROTOCOL_STREAM = "relay_stream_v1"
RELAY_PROTOCOL_ALIASES = frozenset({"encrypted_relay_v1", RELAY_PROTOCOL_STREAM})


def _healthy(value: Any) -> bool:
    """Only the exact string counts: a truthy dict is not proof of a healthy path."""

    return value == "ok"


def select_route(
    *,
    direct_state: Any,
    relay_state: Any,
    current: str | None = None,
    lan_ok_streak: int = 0,
    switch_back_samples: int = LAN_SWITCH_BACK_SAMPLES,
) -> dict[str, Any]:
    """Decide which path a session should use.

    ``current`` is the path in use right now (``None`` when the session is new).
    ``lan_ok_streak`` is how many consecutive healthy LAN samples the caller has
    already counted, including this one; the caller owns the counter because only
    it knows the probe cadence.
    """

    required = max(1, int(switch_back_samples))
    streak = max(0, int(lan_ok_streak))
    direct_ok = _healthy(direct_state)
    relay_ok = _healthy(relay_state)

    if direct_ok and current == RELAY:
        if relay_ok and streak < required:
            return {
                "schema_version": SCHEMA_VERSION,
                "route": RELAY,
                "reason": REASON_ALREADY_RELAY,
                "switch_back_pending": True,
                "samples_remaining": required - streak,
            }
        return {
            "schema_version": SCHEMA_VERSION,
            "route": DIRECT,
            "reason": REASON_SWITCH_BACK,
            "switch_back_pending": False,
            "samples_remaining": 0,
        }

    if direct_ok:
        return {
            "schema_version": SCHEMA_VERSION,
            "route": DIRECT,
            "reason": REASON_DIRECT_OK,
            "switch_back_pending": False,
            "samples_remaining": 0,
        }

    if relay_ok:
        return {
            "schema_version": SCHEMA_VERSION,
            "route": RELAY,
            "reason": REASON_RELAY_FALLBACK,
            "switch_back_pending": current == RELAY,
            "samples_remaining": required if current == RELAY else 0,
        }

    return {
        "schema_version": SCHEMA_VERSION,
        "route": NO_ROUTE,
        "reason": REASON_NO_PATH,
        "switch_back_pending": False,
        "samples_remaining": 0,
    }


def relay_admission(
    *,
    sessions: int,
    frame_bytes: int = 0,
    queued: int = 0,
    max_sessions: int = MAX_RELAY_SESSIONS,
    max_frame_bytes: int = MAX_RELAY_FRAME_BYTES,
    max_queue: int = MAX_RELAY_QUEUE,
) -> dict[str, Any]:
    """Answer whether one more relay use fits inside the shared budget.

    Three independent ceilings, checked in the order a caller can act on them:
    the frame it is about to send, the backlog it already has, then the session
    count. A refusal names the ceiling so the caller can shed the right thing
    instead of retrying blindly.
    """

    if int(frame_bytes) > int(max_frame_bytes):
        return {"admitted": False, "reason": REASON_RELAY_FRAME}
    if int(queued) >= int(max_queue):
        return {"admitted": False, "reason": REASON_RELAY_BACKLOG}
    if int(sessions) >= int(max_sessions):
        return {"admitted": False, "reason": REASON_RELAY_SESSIONS}
    return {"admitted": True, "reason": "relay_budget_ok"}


__all__ = [
    "SCHEMA_VERSION",
    "DIRECT",
    "RELAY",
    "NO_ROUTE",
    "LAN_SWITCH_BACK_SAMPLES",
    "MAX_RELAY_SESSIONS",
    "MAX_RELAY_FRAME_BYTES",
    "MAX_RELAY_QUEUE",
    "REASON_DIRECT_OK",
    "REASON_RELAY_FALLBACK",
    "REASON_ALREADY_RELAY",
    "REASON_SWITCH_BACK",
    "REASON_NO_PATH",
    "REASON_RELAY_SESSIONS",
    "REASON_RELAY_FRAME",
    "REASON_RELAY_BACKLOG",
    "select_route",
    "relay_admission",
]
