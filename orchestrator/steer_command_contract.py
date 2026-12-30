"""Shared, connector-neutral parsing rules for the ``/steer`` command body.

``/steer`` is a course-correction sentence, not a list of words.  The whole
body travels as one opaque argument so its length, punctuation, newlines and
spacing never depend on a word-count or short-argument limit.  Validation
failures stay typed so callers can report them instead of an uncertain outcome.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

MAX_STEER_DIRECTION_CHARS = 65_536
MAX_STEER_COMMAND_CHARS = MAX_STEER_DIRECTION_CHARS + 256
_STEER_LINE_RE = re.compile(r"^\s*/steer(?:@[A-Za-z0-9_]+)?(?:\s|$)", re.IGNORECASE)


class SteerCommandContractError(ValueError):
    """A public, typed ``/steer`` validation failure."""

    def __init__(self, code: str, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.error_code = code
        self.error_message = message
        self.status = int(status)
        self.request_outcome = "rejected"


def is_steer_command_line(command_line: str) -> bool:
    return isinstance(command_line, str) and bool(_STEER_LINE_RE.match(command_line))


def _strip_wrapping_quotes(body: str) -> str:
    if (
        len(body) >= 2
        and body[0] == body[-1]
        and body[0] in {'"', "'"}
        and body.count(body[0]) == 2
    ):
        return body[1:-1]
    return body


def validate_steer_direction(body: str) -> str:
    normalized = str(body or "").strip()
    if not normalized:
        return ""
    if len(normalized) > MAX_STEER_DIRECTION_CHARS:
        raise SteerCommandContractError(
            "steer_direction_too_large",
            "Steer direction is too long. The direction text maximum is "
            f"{MAX_STEER_DIRECTION_CHARS} characters.",
            status=413,
        )
    if any(
        (ord(char) < 32 and char not in "\n\r\t") or ord(char) == 127
        for char in normalized
    ):
        raise SteerCommandContractError(
            "steer_direction_invalid",
            "Steer direction contains invalid control characters.",
            status=400,
        )
    return normalized


def normalize_steer_arguments(arguments: Iterable[Any] | None) -> list[str]:
    """Merge any word list back into one opaque direction argument.

    A frontend may send the sentence already whole, or split into words from a
    command picker.  Both arrive as one body; there is no 64-word ceiling.
    """
    raw = [str(item) for item in (arguments or [])]
    if not raw:
        return []
    body = raw[0] if len(raw) == 1 else " ".join(raw)
    normalized = validate_steer_direction(_strip_wrapping_quotes(body.strip()))
    return [normalized] if normalized else []


def parse_steer_command_arguments(remainder: str) -> list[str]:
    return normalize_steer_arguments([str(remainder or "")])


def admit_session_steer(
    store: Any,
    *,
    session_id: str,
    owner_id: str,
    expected_context_generation: Any = None,
    idempotency_key: str | None = None,
) -> dict[str, Any] | None:
    """Judge a ``/steer`` against the Session as it stands right now.

    Returns the receipt of the Run this ``Idempotency-Key`` already admitted,
    or ``None`` when this request still owns admission.  A stale context
    generation is refused with ``SessionConflict``.  Both the local command
    path and the Function Worker path judge with this one rule, so the answer
    never depends on which process happens to hold the command lock.
    """

    from orchestrator.session_store import SessionConflict

    current = store.get_session(session_id, owner_id=owner_id, include_deleted=False)
    if expected_context_generation is not None and int(
        expected_context_generation
    ) != int(current.get("context_generation") or 1):
        raise SessionConflict("session_context_generation_changed")
    key = str(idempotency_key or "").strip()
    if not key:
        return None
    existing = store.find_run_by_idempotency(
        session_id=session_id,
        owner_id=owner_id,
        idempotency_key=key,
    )
    if existing is None:
        return None
    return {
        "run_id": existing["run_id"],
        "message_id": existing["user_message_id"],
        "request_id": existing["request_id"],
        "state": existing["state"],
    }


__all__ = [
    "MAX_STEER_COMMAND_CHARS",
    "MAX_STEER_DIRECTION_CHARS",
    "SteerCommandContractError",
    "admit_session_steer",
    "is_steer_command_line",
    "normalize_steer_arguments",
    "parse_steer_command_arguments",
    "validate_steer_direction",
]
