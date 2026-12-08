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

#: Bounded types a report field may carry.  A field the schema for its kind does
#: not describe never leaves the machine, whatever it happens to be called, and
#: every described field is coerced to its declared type (or enumeration).
T_INT = "int"
T_NUMBER = "number"
T_BOOL = "bool"
T_TEXT = "text"
T_LABEL = "label"
T_ENUM = "enum"
T_TEXT_LIST = "text-list"

#: A same-shaped label: ``agent.started``, ``policy.denied``.  Never free text.
LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,39}$")

#: A long opaque run (an API key, a token, a hash fragment).  Free text is never
#: allowed to carry one, at any level.
#: Metadata is not free text.  A field whose name promises a timestamp, a digest,
#: a label, a model name or a count has to carry exactly that shape at every level:
#: a type tag plus a length cap only proves the value is a string, not that it is
#: metadata.  Unlisted names fall through -- the per-kind schema already decided
#: whether the field may travel at all.
EPOCH_MIN = 1_700_000_000  # 2023-11-14
EPOCH_MAX = 4_102_444_800  # 2100-01-01
_TIMESTAMP_KEYS = frozenset(
    {"occurred_at_epoch", "sent_at_epoch", "reported_at_epoch", "queued_at_epoch", "epoch"}
)
_DIGEST_KEYS = frozenset({"state_digest", "digest", "content_digest", "sha256"})
_LABEL_KEYS = frozenset({"event", "status", "kind", "role", "level", "activity"})
_MODEL_KEYS = frozenset({"model", "preset", "voice", "engine", "provider"})
_COUNT_KEYS = frozenset({"count", "total", "version", "policy_version", "sequence", "revision"})
_COUNT_SUFFIXES = ("_count", "_seconds", "_ms", "_gb", "_pct", "_version", "_sequence")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._:/+-]{0,63}$")
_HEX_DIGITS = frozenset("0123456789abcdef")


#: Fields that promise a *time* while the schema types them as text: a string
#: in one of these is somebody's sentence, not a timestamp, so it stays home.
_TEXT_EPOCH_KEYS = frozenset(
    {"at", "started_at", "finished_at", "queued_at", "reported_at", "sent_at"}
)

#: Fields that promise an identifier: a receipt, a report, an acknowledgement.
_IDENTIFIER_KEYS = frozenset({"receipt_id", "report_id", "request_id", "ack_id"})
IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")

#: Fields that promise *which sections were applied*: labels, never prose.
_APPLIED_KEYS = frozenset({"applied", "applied_items", "applied_projects"})

#: The only sections a managed instance may ever report as applied.  The
#: orchestration module keeps ``SECTIONS`` in this order; a test asserts the
#: two agree, so a caller can never invent an applied item that does not exist.
APPLIED_ITEMS = frozenset({"model", "credentials", "compute_voice", "agent", "control"})


def _is_hex64(value):
    return isinstance(value, str) and len(value) == 64 and set(value.lower()) <= _HEX_DIGITS


def report_epoch(value: Any) -> int | float | None:
    """Validate a report envelope stamp without rounding its seconds."""
    if type(value) in (int, float) and EPOCH_MIN <= value <= EPOCH_MAX:
        return value
    return None


def semantic_ok(name, value, trusted_models=None):
    """True when ``value`` really is the kind of metadata ``name`` promises.

    ``trusted_models`` is the catalogue this host actually runs: when it is
    given, a model field has to name a real model rather than merely look like
    one.
    """

    key = str(name).lower()
    if key in _TIMESTAMP_KEYS or key.endswith("_at_epoch"):
        stamp = report_epoch(value)
        return stamp is not None and (type(stamp) is int or stamp.is_integer())
    if key in _DIGEST_KEYS or key.endswith("_digest") or key.endswith("_sha256"):
        return _is_hex64(value)
    if key in _LABEL_KEYS:
        return isinstance(value, str) and bool(LABEL_RE.match(value))
    if key in _MODEL_KEYS:
        if not (
            isinstance(value, str)
            and MODEL_RE.match(value)
            and not SECRET_VALUE_RE.search(value)
        ):
            return False
        # Only a model this host actually runs may be named: otherwise any
        # caller picks a plausible string and the report asserts a model that
        # never ran here.
        # An empty catalogue means nothing can be confirmed: the caller passes
        # the empty set to get fail-closed behaviour.
        return trusted_models is None or value in trusted_models
    if key in _COUNT_KEYS or key.endswith(_COUNT_SUFFIXES):
        return type(value) in (int, float)
    if key in _TEXT_EPOCH_KEYS:
        # Declared as text, but a time is an epoch or it is prose: accept the
        # integer and its digit-only serialisation, nothing else.
        if type(value) is int:
            return EPOCH_MIN <= value <= EPOCH_MAX
        if type(value) is float:
            # The queue stores epochs as float; an integral one is still a real
            # stamp, and dropping it made the peer fall back to arrival time.
            return value.is_integer() and EPOCH_MIN <= value <= EPOCH_MAX
        return (
            isinstance(value, str)
            and value.isdigit()
            and EPOCH_MIN <= int(value) <= EPOCH_MAX
        )
    if key in _IDENTIFIER_KEYS:
        return isinstance(value, str) and bool(IDENTIFIER_RE.match(value))
    if key in _APPLIED_KEYS:
        if not isinstance(value, (list, tuple)):
            return False
        # Applied items come from the fixed set of sections, never from prose:
        # a label that merely looks tidy still claims a section that cannot be
        # written here.
        return all(
            isinstance(entry, str)
            and bool(LABEL_RE.match(entry))
            and entry in APPLIED_ITEMS
            for entry in value
        )
    return True


def project_content(text):
    """The single safe projection for an L1 free-text field, or ``None``.

    Free text may only originate from the locally built report (``CONTENT_FIELDS``);
    this is the verifiable rule applied to it: scrub, then reject anything that
    still looks like a credential or carries control bytes, then cap.
    """

    if not isinstance(text, str):
        return None
    cleaned = scrub(text, MAX_SNIPPET)
    if not cleaned.strip():
        return None
    # Redaction happening at all means the text carried credential material:
    # the zero-credential boundary is met by dropping the field, not by shipping
    # a partly redacted sentence whose placement still hints at the secret.
    if "[redacted]" in cleaned:
        return None
    if SECRET_VALUE_RE.search(cleaned):
        return None
    if any(char not in "\t\n " and not char.isprintable() for char in cleaned):
        return None
    return cleaned


HIGH_ENTROPY_RE = re.compile(r"[A-Za-z0-9_\-]{32,}")

#: Free bodies exist only in a report that carries content by definition (L1).
CONTENT_FIELDS = (
    "text",
    "content",
    "message",
    "prompt",
    "body",
    "input",
    "query",
    "reason",
    "detail",
)

#: field name -> (type, constraint, most private level that may still carry it).
#: L3 is metadata only: counters, timestamps, model names, activity counts and
#: content-free event statistics.  L2 adds names of things.  Content is L1.
REPORT_SCHEMAS: dict[str, dict[str, tuple[str, Any, str]]] = {
    "heartbeat": {
        "policy_version": (T_INT, None, LEVEL_L3),
        "role": (
            T_ENUM,
            frozenset({"standalone", "administrator", "managed"}),
            LEVEL_L3,
        ),
        "owner_only": (T_BOOL, None, LEVEL_L3),
        "state_digest": (T_TEXT, 64, LEVEL_L3),
        "level": (T_ENUM, frozenset(LEVELS), LEVEL_L3),
    },
    "receipt": {
        "policy_version": (T_INT, None, LEVEL_L3),
        "ok": (T_BOOL, None, LEVEL_L3),
        "receipt_id": (T_TEXT, 64, LEVEL_L3),
        "applied": (T_TEXT_LIST, 8, LEVEL_L3),
        "status": (T_LABEL, 32, LEVEL_L2),
    },
    "event": {
        # Metadata: counters, timestamps, model names, event statistics.
        "event": (T_LABEL, 40, LEVEL_L3),
        "kind": (T_LABEL, 40, LEVEL_L3),
        "at": (T_TEXT, 40, LEVEL_L3),
        "started_at": (T_TEXT, 40, LEVEL_L3),
        "finished_at": (T_TEXT, 40, LEVEL_L3),
        "window": (T_TEXT, 32, LEVEL_L3),
        "count": (T_INT, None, LEVEL_L3),
        "counts": (T_INT, None, LEVEL_L3),
        "tokens": (T_INT, None, LEVEL_L3),
        "tokens_in": (T_INT, None, LEVEL_L3),
        "tokens_out": (T_INT, None, LEVEL_L3),
        "token_count": (T_INT, None, LEVEL_L3),
        "cost_usd": (T_NUMBER, None, LEVEL_L3),
        "cost_credits": (T_NUMBER, None, LEVEL_L3),
        "latency_ms": (T_NUMBER, None, LEVEL_L3),
        "duration_ms": (T_NUMBER, None, LEVEL_L3),
        "retries": (T_INT, None, LEVEL_L3),
        "model": (T_TEXT, 64, LEVEL_L3),
        "status": (T_LABEL, 40, LEVEL_L3),
        # L2: which agent or tool, never what it said.
        "agent": (T_TEXT, 64, LEVEL_L2),
        "agents": (T_TEXT_LIST, 8, LEVEL_L2),
        "tool": (T_TEXT, 64, LEVEL_L2),
        "tools": (T_TEXT_LIST, 8, LEVEL_L2),
        "violation": (T_LABEL, 40, LEVEL_L2),
        "violations": (T_TEXT_LIST, 8, LEVEL_L2),
        "policy_event": (T_LABEL, 40, LEVEL_L2),
        # L2 only with an explicit snippet authorisation.
        "snippet": (T_TEXT, MAX_SNIPPET, LEVEL_L2),
        "violation_snippet": (T_TEXT, MAX_SNIPPET, LEVEL_L2),
    },
    # A departure notice carries the machine's identity and nothing else.
    "unpair": {},
}

_MISS = object()


def _scrub_run(match: "re.Match[str]") -> str:
    """A long hex run is a digest; a long run mixing character classes is opaque
    enough to be a credential.  Prose (one repeated kind of character) is not."""

    token = match.group(0)
    if len(token) <= 64 and all(char in "0123456789abcdefABCDEF" for char in token):
        return token
    classes = sum(
        (
            any(char.islower() for char in token),
            any(char.isupper() for char in token),
            any(char.isdigit() for char in token),
        )
    )
    if classes < 2:
        return token
    return "[redacted]"


def scrub(text: str, limit: int) -> str:
    """Bounded handling for free text: redact, drop control bytes, then cap."""

    cleaned = SECRET_VALUE_RE.sub("[redacted]", text)
    cleaned = HIGH_ENTROPY_RE.sub(_scrub_run, cleaned)
    cleaned = "".join(char for char in cleaned if char.isprintable() or char in "\t\n ")
    return cleaned[:limit]


def _coerce(spec: tuple[str, Any, str], value: Any) -> Any:
    tag, rule, _level = spec
    if tag == T_INT:
        return value if type(value) is int else _MISS
    if tag == T_NUMBER:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return _MISS
        return float(value)
    if tag == T_BOOL:
        return value if isinstance(value, bool) else _MISS
    if tag == T_LABEL:
        if not isinstance(value, str):
            return _MISS
        text = value.strip().lower()
        if not text or len(text) > int(rule) or not LABEL_RE.match(text):
            return _MISS
        return text
    if tag == T_ENUM:
        if isinstance(value, str) and value in rule:
            return value
        return _MISS
    if tag == T_TEXT:
        if not isinstance(value, str):
            return _MISS
        return scrub(value, int(rule) if rule else MAX_STRING)
    if tag == T_TEXT_LIST:
        if not isinstance(value, list):
            return _MISS
        limit = int(rule) if rule else MAX_ITEMS_PER_LIST
        items = [scrub(str(entry), 64) for entry in value if isinstance(entry, str)]
        return items[:limit]
    return _MISS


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
    trusted_models: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Return only what this report *kind* may carry at ``level``.

    The schema is explicit per kind, so a field name alone never qualifies: it
    must be described for the kind, accepted at the level and coerced to the
    declared type or enumeration.  Free text exists only at L1 (capped and
    scrubbed); an L2 snippet needs the administrator's explicit authorisation.
    """

    level = normalise_level(level)
    schema = REPORT_SCHEMAS.get(str(kind))
    if not schema:
        return {}
    source: Mapping[str, Any] = payload if isinstance(payload, Mapping) else {}
    clean: dict[str, Any] = {}
    for name, spec in schema.items():
        if rank(level) > rank(spec[2]):
            # This level is more private than the field allows.
            continue
        if name in SNIPPET_KEYS and level == LEVEL_L2 and not allow_snippet:
            continue
        if name not in source:
            continue
        value = _coerce(spec, source[name])
        if value is _MISS:
            continue
        if not semantic_ok(name, value, trusted_models):
            continue
        clean[name] = value
    if level == LEVEL_L1:
        for name in CONTENT_FIELDS:
            value = source.get(name)
            if name in clean or not isinstance(value, str):
                continue
            projected = project_content(value)
            if projected:
                clean[name] = projected
    return clean

def queue_entry(
    report_id: str,
    kind: str,
    payload: Mapping[str, Any],
    level: str,
    now: float,
    allow_snippet: bool = False,
    trusted_models: frozenset[str] | None = None,
) -> dict[str, Any]:
    """The only shape a queued report takes: already filtered, already redacted.

    The entry keeps *when the report happened*; the moment it is finally posted
    is decided by the send, so a report held offline for a day is not reported
    as a clock skew.
    """

    occurred = float(now)
    return {
        "report_id": str(report_id)[:64],
        "kind": str(kind)[:32],
        "level": normalise_level(level),
        "occurred_at_epoch": occurred,
        "sent_at_epoch": occurred,
        # The queued copy is projected exactly like the online one: re-filtering
        # without the administrator's snippet authorisation silently drops a snippet
        # that was allowed to travel while the peer was still reachable.
        "payload": filter_payload(
        kind, payload, level, allow_snippet=allow_snippet, trusted_models=trusted_models
    ),
    }
def normalise_queue(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    entries: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        payload = item.get("payload")
        generation = item.get("snippet_generation")
        entry = {
            "report_id": str(item.get("report_id") or "")[:64],
            "kind": str(item.get("kind") or "")[:32],
            "level": normalise_level(item.get("level")),
            "occurred_at_epoch": (
                report_epoch(item.get("occurred_at_epoch"))
                or report_epoch(item.get("sent_at_epoch"))
            ),
            "sent_at_epoch": float(item.get("sent_at_epoch") or 0.0),
            "payload": dict(payload) if isinstance(payload, Mapping) else {},
            # The pairing a report was queued under survives the round trip: a
            # reload that dropped it let an unpaired entry pass the send check.
            "pairing": str(item.get("pairing") or "")[:256],
            "pairing_stamp": str(item.get("pairing_stamp") or "")[:64],
            "snippet_generation": generation if type(generation) is int and generation >= 0 else None,
            # The lease survives a reload, otherwise a restart mid-flight
            # looks exactly like a lost entry.
            "claimed_at": float(item.get("claimed_at") or 0.0),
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



def prune(
    queue: Iterable[Mapping[str, Any]],
    level: str,
    now: float,
) -> tuple[list[dict[str, Any]], int]:
    """What stays in the queue, and how many entries were dropped.

    An entry is dropped when it is older than ``QUEUE_TTL_SECONDS`` or carries
    more detail than the level now allows.  The kept list is what the caller
    must persist: a dropped entry has to stop being counted as remaining.
    """

    level = normalise_level(level)
    keep: list[dict[str, Any]] = []
    dropped = 0
    for item in normalise_queue(list(queue)):
        captured = float(item.get("sent_at_epoch") or 0.0)
        if captured and now - captured > QUEUE_TTL_SECONDS:
            dropped += 1
            continue
        if more_detailed_than(str(item.get("level")), level):
            dropped += 1
            continue
        keep.append(item)
    return keep, dropped


def drainable(
    queue: Iterable[Mapping[str, Any]],
    level: str,
    now: float,
) -> tuple[list[dict[str, Any]], int]:
    """Split the queue into what may be sent now and how many entries are dropped."""

    return prune(queue, level, now)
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
