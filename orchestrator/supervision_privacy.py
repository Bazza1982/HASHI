"""Supervision M3: local filtering, a bounded offline queue and report summaries.

A Managed machine decides what leaves it *before* anything is written to the
wire.  Three levels, most private first (the default is the most private one):

``l3``
    Metadata only: timestamps, model names, token and cost counters, agent
    activity counts and content-free safety-event statistics.  Message text,
    prompts, paths, arguments and credentials never leave the machine.

``l2``
    The L3 metadata plus a structured summary the Administrator can read
    without spending another model call: agent and tool names, policy events,
    and a violation snippet only when the owner authorised snippets.

``l1``
    The full report the caller produced, minus credentials.

Redaction is not a level: credential-shaped keys are dropped at every level, and
a string that looks like a bearer token is replaced by a marker.

The queue is bounded in items and in age.  Lowering the level (or switching
Supervision off) clears whatever was captured under a broader permission, so a
downgrade never leaves richer data waiting to be sent.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

LEVEL_L1 = "l1"
LEVEL_L2 = "l2"
LEVEL_L3 = "l3"
DEFAULT_LEVEL = LEVEL_L3
LEVELS = (LEVEL_L1, LEVEL_L2, LEVEL_L3)
RANK = {LEVEL_L1: 1, LEVEL_L2: 2, LEVEL_L3: 3}

#: Queued reports are bounded: at most this many, and no older than this.
QUEUE_MAX_ITEMS = 50
QUEUE_TTL_SECONDS = 24 * 60 * 60

#: Strings longer than this are truncated even at L1: a report is a description,
#: not a transcript dump.
MAX_STRING = 400
MAX_SNIPPET = 200
MAX_ITEMS_PER_LIST = 32
MAX_DEPTH = 3

SECRET_KEY_RE = re.compile(
    r"(pass(word|wd)?|secret|token|api[_-]?key|credential|authori[sz]ation|cookie"
    r"|private[_-]?key|bearer|session[_-]?key)",
    re.I,
)
SECRET_VALUE_RE = re.compile(r"\b(bearer\s+[A-Za-z0-9._-]{8,}|sk-[A-Za-z0-9]{8,})\b", re.I)

#: Names that contain "token" are counters, not credentials.
MEASUREMENT_TOKEN_KEYS = frozenset(
    {
        "tokens",
        "tokens_in",
        "tokens_out",
        "token_count",
        "token_budget",
        "token_limit",
        "max_tokens",
    }
)

#: A value under one of these keys is content, not a measurement.
CONTENT_KEYS = frozenset(
    {
        "text",
        "message",
        "messages",
        "prompt",
        "prompts",
        "content",
        "transcript",
        "conversation",
        "history",
        "args",
        "arguments",
        "params",
        "parameters",
        "path",
        "paths",
        "file",
        "files",
        "cwd",
        "stdout",
        "stderr",
        "output",
        "outputs",
        "body",
        "input",
        "query",
        "url",
        "urls",
        "detail",
        "details",
        "reason",
    }
)

#: Strings an L3 report may carry.  Everything else textual is dropped.
METADATA_TEXT_KEYS = frozenset(
    {
        "instance",
        "role",
        "state_digest",
        "model",
        "status",
        "event",
        "kind",
        "level",
        "report_id",
        "receipt_id",
        "applied",
        "policy_version",
        "started_at",
        "finished_at",
        "at",
        "window",
    }
)

#: Additional keys L2 may carry (names of things, never their contents).
SUMMARY_TEXT_KEYS = frozenset(
    {
        "agent",
        "agents",
        "tool",
        "tools",
        "policy_event",
        "policy_events",
        "violation",
        "violations",
    }
)

#: Snippet keys: content, allowed only at L2 with an explicit authorisation (or
#: at L1, where content is allowed by definition).
SNIPPET_KEYS = frozenset({"snippet", "violation_snippet"})


def parse_level(value: Any) -> str | None:
    """Return the canonical level for ``value``, or ``None`` when unrecognised."""

    if isinstance(value, str):
        text = value.strip().lower()
        if text in RANK:
            return text
    return None


def normalise_level(value: Any, default: str = DEFAULT_LEVEL) -> str:
    return parse_level(value) or default


def rank(level: str) -> int:
    return RANK.get(normalise_level(level), RANK[DEFAULT_LEVEL])


def more_detailed_than(level: str, other: str) -> bool:
    """True when ``level`` carries more detail than ``other``."""

    return rank(level) < rank(other)


def _secret_key(name: Any) -> bool:
    text = str(name)
    if text.lower() in MEASUREMENT_TOKEN_KEYS:
        return False
    return bool(SECRET_KEY_RE.search(text))


def _clean_string(value: str, limit: int) -> str:
    return SECRET_VALUE_RE.sub("[redacted]", value)[:limit]


def redact(value: Any, *, depth: int = 0) -> Any:
    """Drop credential-shaped keys and inline bearer tokens, at every level."""

    if depth > MAX_DEPTH:
        return None
    if isinstance(value, Mapping):
        clean: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            if _secret_key(name):
                continue
            cleaned = redact(item, depth=depth + 1)
            if cleaned is not None:
                clean[name] = cleaned
        return clean
    if isinstance(value, (list, tuple)):
        items = [redact(item, depth=depth + 1) for item in list(value)[:MAX_ITEMS_PER_LIST]]
        return [item for item in items if item is not None]
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return _clean_string(value, MAX_STRING)
    return None


def _scalar(value: Any) -> bool:
    return isinstance(value, (bool, int, float))


def filter_payload(
    kind: str,
    payload: Mapping[str, Any] | None,
    level: str,
    *,
    allow_snippet: bool = False,
) -> dict[str, Any]:
    """Return the payload that may leave this machine at ``level``.

    The levels differ only in *which keys* survive; redaction applies to all of
    them, so a credential never leaves at any level.
    """

    level = normalise_level(level)
    source = redact(dict(payload or {}))
    if not isinstance(source, Mapping):
        return {}
    if level == LEVEL_L1:
        return dict(source)

    allowed_text = METADATA_TEXT_KEYS
    snippet_ok = False
    if level == LEVEL_L2:
        allowed_text = METADATA_TEXT_KEYS | SUMMARY_TEXT_KEYS
        snippet_ok = bool(allow_snippet)
        if snippet_ok:
            allowed_text = allowed_text | SNIPPET_KEYS

    clean: dict[str, Any] = {}
    for key, value in source.items():
        name = str(key)
        lowered = name.lower()
        if lowered in SNIPPET_KEYS and not snippet_ok:
            continue
        if lowered in CONTENT_KEYS:
            continue
        if _scalar(value):
            clean[name] = value
            continue
        if isinstance(value, str) and name in allowed_text:
            limit = MAX_SNIPPET if name in SNIPPET_KEYS else 64
            clean[name] = value[:limit]
            continue
        if isinstance(value, list) and name in allowed_text:
            if all(isinstance(item, str) for item in value):
                clean[name] = [item[:64] for item in value[:8]]
    return clean


def queue_entry(
    report_id: str,
    kind: str,
    payload: Mapping[str, Any],
    level: str,
    now: float,
) -> dict[str, Any]:
    """The only shape a queued report takes: already filtered, already redacted."""

    return {
        "report_id": str(report_id)[:64],
        "kind": str(kind),
        "level": normalise_level(level),
        "sent_at_epoch": float(now),
        "payload": filter_payload(kind, payload, level),
    }


def normalise_queue(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    entries: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        payload = item.get("payload")
        entry = {
            "report_id": str(item.get("report_id") or "")[:64],
            "kind": str(item.get("kind") or "")[:32],
            "level": normalise_level(item.get("level")),
            "sent_at_epoch": float(item.get("sent_at_epoch") or 0.0),
            "payload": dict(payload) if isinstance(payload, Mapping) else {},
        }
        if entry["kind"]:
            entries.append(entry)
    return entries[-QUEUE_MAX_ITEMS:]


def enqueue(
    queue: Iterable[Mapping[str, Any]],
    entry: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Append one report, keeping the newest ``QUEUE_MAX_ITEMS``."""

    items = [dict(item) for item in queue]
    items.append(dict(entry))
    return items[-QUEUE_MAX_ITEMS:]


def drainable(
    queue: Iterable[Mapping[str, Any]],
    level: str,
    now: float,
) -> tuple[list[dict[str, Any]], int]:
    """Split the queue into what may be sent now and how many entries are dropped.

    An entry is dropped when it is older than ``QUEUE_TTL_SECONDS`` or carries
    more detail than the level currently allows.
    """

    level = normalise_level(level)
    sendable: list[dict[str, Any]] = []
    dropped = 0
    for item in normalise_queue(list(queue)):
        captured = float(item.get("sent_at_epoch") or 0.0)
        if captured and now - captured > QUEUE_TTL_SECONDS:
            dropped += 1
            continue
        if more_detailed_than(str(item.get("level")), level):
            dropped += 1
            continue
        sendable.append(item)
    return sendable, dropped


def clear_beyond(
    queue: Iterable[Mapping[str, Any]],
    level: str | None,
) -> tuple[list[dict[str, Any]], int]:
    """Prune the queue after a downgrade; ``level=None`` clears everything."""

    items = normalise_queue(list(queue))
    if level is None:
        return [], len(items)
    keep = [item for item in items if not more_detailed_than(str(item.get("level")), level)]
    return keep, len(items) - len(keep)


def describes(level: str) -> dict[str, Any]:
    """What a report at ``level`` is allowed to say about itself."""

    level = normalise_level(level)
    return {
        "level": level,
        "includes_content": level == LEVEL_L1,
        "includes_names": rank(level) <= RANK[LEVEL_L2],
    }
