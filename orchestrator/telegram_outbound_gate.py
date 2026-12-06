"""One outbound gate for Telegram: the instance switch stops every send.

``/telegram off global`` (and the safety silence, which is a superset) already
decide Run-level mirror delivery in :mod:`orchestrator.frontend_delivery`.
Every outbound path that does not answer a real Telegram conversation must ask
the same switch through this module instead of trusting its own purpose label,
so an explicit notification, a background-job notice or a failover notice cannot
slip past it.  The in-instance record of the message is kept; only the Telegram
send stops.
"""
from __future__ import annotations

from typing import Any

# Outcome reported for an outbound send that the instance switch stopped.
BLOCKED_BY_GLOBAL_OFF = "blocked_by_global_telegram_off"
BLOCKED_MESSAGE = (
    "Telegram delivery is off for this instance (/telegram off global). "
    "Nothing was sent to Telegram; the message is kept in this instance."
)


def telegram_state_root(runtime: Any) -> Any | None:
    """Return the instance state root this runtime's outbound sends belong to."""

    config = getattr(runtime, "global_config", None)
    return getattr(config, "bridge_home", None) or getattr(
        config, "project_root", None
    )


def telegram_outbound_blocked(runtime: Any) -> bool:
    """Return True when the instance switch forbids this Telegram send.

    Reads fail open exactly like the mirror store itself: a missing or damaged
    preference document must never silence an instance on its own.
    """

    if runtime is None:
        return False
    root = telegram_state_root(runtime)
    if root is None:
        return False
    from orchestrator.frontend_delivery import instance_mirror_globally_off

    try:
        return bool(instance_mirror_globally_off(root))
    except Exception:
        return False


def telegram_conversation_owner(owner_id: Any) -> bool:
    """Return True when the owner id is a real Telegram conversation.

    A reply to the person's own Telegram message is not a mirror: the switch
    stops outbound mirrors and notifications, not the answer they asked for.
    """

    return str(owner_id or "").strip().startswith("telegram-user:")


def telegram_dispatch_blocked(runtime: Any, owner_id: Any) -> bool:
    """Return True when a claimed Event must be suppressed instead of sent."""

    return not telegram_conversation_owner(owner_id) and telegram_outbound_blocked(
        runtime
    )


__all__ = [
    "BLOCKED_BY_GLOBAL_OFF",
    "BLOCKED_MESSAGE",
    "telegram_conversation_owner",
    "telegram_dispatch_blocked",
    "telegram_outbound_blocked",
    "telegram_state_root",
]
