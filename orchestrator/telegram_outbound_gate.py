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


def telegram_state_root(sender: Any) -> Any | None:
    """Return the instance state root this sender's outbound sends belong to.

    Accepts an Agent runtime (global_config) or a kernel (global_cfg), so the
    worker-less failover notice reads the same switch as every other outbound
    path.
    """

    config = getattr(sender, "global_config", None) or getattr(
        sender, "global_cfg", None
    )
    return getattr(config, "bridge_home", None) or getattr(
        config, "project_root", None
    )


def telegram_state_root_blocked(state_root: Any) -> bool:
    """Return True when the instance switch at state_root forbids Telegram.

    Reads fail open exactly like the mirror store itself: a missing or damaged
    preference document must never silence an instance on its own.
    """

    if state_root is None:
        return False
    from orchestrator.frontend_delivery import instance_mirror_globally_off

    try:
        return bool(instance_mirror_globally_off(state_root))
    except Exception:
        return False


def telegram_outbound_blocked(sender: Any) -> bool:
    """Return True when the instance switch forbids this sender's Telegram send."""

    if sender is None:
        return False
    return telegram_state_root_blocked(telegram_state_root(sender))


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
    "telegram_state_root_blocked",
]
