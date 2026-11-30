"""HChat reply policy: one structured answer to "what happens to the reply?".

Three modes, carried as a delivery-frame field instead of being inferred from
prose:

``receipt``
    Default.  The peer answers normally and its answer is archived on the
    sender side for the next model turn.  The sender starts no turn of its own.
``no_reply``
    One-way notice.  The peer may work, but the runtime suppresses its reply.
    The sender shows "delivered, no reply expected".
``act_on_reply``
    The peer's answer re-enters the sender as a real turn: read it, report or
    act, and never send another HChat message back to the peer.

The wire format stays optional and backward compatible: the field is only sent
when the policy is not ``receipt`` and a missing field always means
``receipt``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

HCHAT_CONTEXT_KEY = "_hchat_context"
MESSAGE_CONTEXT_KEY = "message_context_snapshot"

REPLY_POLICY_RECEIPT = "receipt"
REPLY_POLICY_NO_REPLY = "no_reply"
REPLY_POLICY_ACT_ON_REPLY = "act_on_reply"

REPLY_POLICIES = frozenset(
    {REPLY_POLICY_RECEIPT, REPLY_POLICY_NO_REPLY, REPLY_POLICY_ACT_ON_REPLY}
)

# Leading, bracketed tags.  Brackets keep ordinary prose such as "不用回复" from
# being misread, and both languages are accepted so any agent can use them.
_TAG_POLICIES: tuple[tuple[str, str], ...] = (
    ("[do not reply]", REPLY_POLICY_NO_REPLY),
    ("[不用回复]", REPLY_POLICY_NO_REPLY),
    ("[act on reply]", REPLY_POLICY_ACT_ON_REPLY),
    ("[收到后处理]", REPLY_POLICY_ACT_ON_REPLY),
)

NO_REPLY_INSTRUCTION = (
    "HChat one-way notice: do the work described below if it is yours to do. "
    "Do not send a reply to the sender; this notice expects no answer and the "
    "runtime suppresses one."
)

ACT_ON_REPLY_INSTRUCTION = (
    "HChat reply action notice: this is the peer's answer to your earlier "
    "message. Read it and act on it: tell the user what it means and take any "
    "action you are already authorised to take. Do not send another HChat "
    "message back to the peer; the runtime blocks that reply."
)

ACT_ON_REPLY_BLOCKED_NOTICE = (
    "HChat protocol note: this reply closes the exchange. Do not send another "
    "HChat message to the peer; the runtime will refuse it."
)


def normalize_reply_policy(value: Any) -> str:
    """Return one of the three policies; unknown or empty means ``receipt``."""

    candidate = str(value or "").strip().casefold().replace("-", "_")
    if candidate == "no_reply":
        return REPLY_POLICY_NO_REPLY
    if candidate in {"act_on_reply", "actonreply"}:
        return REPLY_POLICY_ACT_ON_REPLY
    return REPLY_POLICY_RECEIPT


def split_reply_policy_tag(text: str | None) -> tuple[str, str]:
    """Return ``(policy, body)`` with one leading policy tag removed.

    Only a leading bracketed tag counts.  A message that merely mentions
    "不用回复" in its prose keeps its body and stays on the default policy.
    """

    body = str(text or "")
    stripped = body.lstrip()
    if not stripped:
        return REPLY_POLICY_RECEIPT, body
    folded = stripped.casefold()
    for tag, policy in _TAG_POLICIES:
        if folded.startswith(tag):
            remainder = stripped[len(tag):]
            remainder = remainder.lstrip(" \t:：-—")
            return policy, remainder
    return REPLY_POLICY_RECEIPT, body


def wire_reply_policy(value: Any) -> str | None:
    """Return the value to put on the wire, or ``None`` for the default."""

    policy = normalize_reply_policy(value)
    return None if policy == REPLY_POLICY_RECEIPT else policy


def reply_policy_instruction(policy: Any) -> str:
    """Instruction appended when a turn *is* started for an act-on-reply."""

    return ACT_ON_REPLY_INSTRUCTION if normalize_reply_policy(policy) == REPLY_POLICY_ACT_ON_REPLY else ""


def inbound_reply_policy(metadata: Any) -> str:
    """Read the structured policy from request metadata, then message context.

    The frame field wins.  A transport that cannot carry the field (Exchange v1
    today) leaves it absent, which is the documented ``receipt`` default.
    """

    if not isinstance(metadata, Mapping):
        return REPLY_POLICY_RECEIPT
    declared = metadata.get(HCHAT_CONTEXT_KEY)
    if isinstance(declared, Mapping) and declared.get("reply_policy"):
        return normalize_reply_policy(declared.get("reply_policy"))
    snapshot = metadata.get(MESSAGE_CONTEXT_KEY)
    if isinstance(snapshot, Mapping):
        exchange_message = snapshot.get("exchange_message")
        if isinstance(exchange_message, Mapping) and exchange_message.get(
            "reply_policy"
        ):
            return normalize_reply_policy(exchange_message.get("reply_policy"))
    return REPLY_POLICY_RECEIPT


def local_reply_policy_for(
    original_message_id: Any,
    *,
    local_instance: Any,
    conversation_id: str,
    from_instance: str,
    from_agent: str,
    to_agent: str,
) -> str:
    """Decide what an answer means from our own record of the message we sent.

    Every transport registers a durable outbound correlation before it sends,
    and that record already carries the policy this sender chose.  A reply is
    an answer to *our* message, so only that record decides whether it starts
    work; a field on the answer is the peer's claim and never consulted.

    A missing record is the documented default: a receipt.  That is also what
    routes which cannot carry the field produce, so an older peer and a lost
    record behave identically.
    """

    message_id = str(original_message_id or "").strip()
    instance = str(local_instance or "").strip().upper()
    if not message_id or not instance:
        return REPLY_POLICY_RECEIPT
    from remote.protocol_outbound import get_outbound_correlation

    correlation = get_outbound_correlation(message_id, local_instance=instance)
    expected = {
        "conversation_id": conversation_id,
        "from_instance": instance,
        "from_agent": to_agent.casefold(),
        "to_instance": from_instance.upper(),
        "to_agent": from_agent.casefold(),
    }
    if not isinstance(correlation, Mapping) or any(
        correlation.get(field) != value for field, value in expected.items()
    ):
        return REPLY_POLICY_RECEIPT
    return normalize_reply_policy(correlation.get("reply_policy"))
# HASHI-Fingerprint: hfp_9e9198e102df49e4adff314fa05b89c6
