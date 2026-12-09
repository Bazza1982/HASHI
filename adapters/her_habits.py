"""HER-local Habit planning, Meditation, and file maintenance.

This module deliberately has no dependency on HASHI's orchestration skills.
Habit scope is implicit in the owning agent workspace.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import unicodedata
import uuid
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from orchestrator.her_json_repair import render_json_repair_input
from orchestrator.file_permissions import tighten_fd_permissions
from orchestrator.process_resources import path_lock as process_path_lock

HABIT_FORMAT = "her-habit-v1"
MEDITATION_JOB_FORMAT = "her-habit-meditation-job-v1"
HABIT_AUDIT_FORMAT = "her-habit-audit-v1"
HABIT_MEDITATION_ENV = "HASHI_HER_HABIT_MEDITATION"
HABIT_ADVISORY_CONTEXT_ENV = "HASHI_HER_HABIT_ADVISORY_CONTEXT"
# LEGACY HER V1 JOURNAL METADATA ONLY. Existing files may still contain these
# historical values, but no current execution path applies them.
LEGACY_MAX_MEDITATION_ATTEMPTS = 3
LEGACY_MAX_HABIT_NOTIFICATION_ATTEMPTS = 3
HABIT_TITLE_MAX_CHARS = 48
HABIT_TITLE_MAX_WORDS = 10
HABIT_METADATA_MAX_CHARS = 400
HABIT_METADATA_MAX_WORDS = 60
HABIT_BODY_MAX_CHARS = 2_000
HABIT_BODY_MAX_WORDS = 250
HABIT_SHORT_REFERENCE_MIN_CHARS = 8
# HER requires at least one valid name when --allowedTools is present. Keep the
# Meditation subprocess read-only and expose only the least-capable standard
# filesystem tool; the prompt still instructs the model not to call it.
MEDITATION_ALLOWED_TOOLS = ("read_file",)

_HABIT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")
_LATIN_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_.:/\\-]*", re.IGNORECASE)
_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+")
_CURRENT_REQUEST_MARKER = "--- CURRENT USER REQUEST — AUTHORITATIVE ---"
_VALID_JOB_STATUSES = frozenset(
    {"pending", "running", "applying", "completed", "no_change", "failed"}
)
_VALID_NOTIFICATION_STATUSES = frozenset(
    {"waiting", "pending", "sending", "sent", "skipped", "failed"}
)
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{24,}\b"),
    re.compile(
        r"(?i)(?:password|passwd|api[_ -]?key|token|secret|authorization|cookie|"
        r"private[_ -]?key)\s*[:=]\s*[^\s,;]+"
    ),
    re.compile(
        r"(?i)[?&](?:access_token|refresh_token|token|key|secret|signature)=[^&#\s]+"
    ),
)
_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (_SECRET_PATTERNS[0], "Bearer [REDACTED]"),
    (_SECRET_PATTERNS[1], "[REDACTED_API_KEY]"),
    (_SECRET_PATTERNS[2], "[REDACTED_BOT_TOKEN]"),
    (_SECRET_PATTERNS[3], "[REDACTED_SECRET]"),
    (_SECRET_PATTERNS[4], "[REDACTED_SECRET_QUERY]"),
)
_STOPWORDS = {
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "by",
    "for",
    "from",
    "in",
    "is",
    "it",
    "of",
    "on",
    "or",
    "that",
    "the",
    "this",
    "to",
    "with",
    "you",
    "your",
}


class MeditationValidationError(ValueError):
    """Raised when Meditation output violates the closed write contract."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_bool(value: Any, *, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    normalized = str(value).strip().casefold()
    if normalized in {"1", "true", "yes", "on", "enabled"}:
        return True
    if normalized in {"0", "false", "no", "off", "disabled"}:
        return False
    return default


def _bounded_int(value: Any, default: int, *, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return min(maximum, max(minimum, parsed))


def _minimum_float(value: Any, default: float, *, minimum: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, parsed)


def _config_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, bool):
        return {"enabled": value}
    return {}


@dataclass(frozen=True)
class HabitMeditationConfig:
    """Resolved HER Habit–Meditation controls.

    Resolution order is global HER config, backend config, then the optional
    process environment override for the enabled flag. Shipped learning is off
    until an operator, a backend entry, the owning agent, or the process
    environment turns it on.
    """

    enabled: bool = False
    max_actions: int = 3
    max_trace_chars: int = 24_000
    max_catalog_habits: int = 200
    meditation_idle_timeout_seconds: float = 180.0

    @classmethod
    def resolve(
        cls,
        global_config: Any,
        backend_extra: Mapping[str, Any] | None,
        *,
        environ: Mapping[str, str] | None = None,
    ) -> HabitMeditationConfig:
        global_her = (
            getattr(global_config, "her_providers", None)
            or {}
        )
        global_raw = (
            global_her.get("habit_meditation")
            if isinstance(global_her, Mapping)
            else None
        )
        extra = dict(backend_extra or {})
        merged = {
            **_config_mapping(global_raw),
            **_config_mapping(extra.get("habit_meditation")),
        }
        if "habit_meditation_enabled" in extra:
            merged["enabled"] = extra["habit_meditation_enabled"]

        env = os.environ if environ is None else environ
        enabled = _parse_bool(merged.get("enabled"), default=False)
        if HABIT_MEDITATION_ENV in env:
            enabled = _parse_bool(env.get(HABIT_MEDITATION_ENV), default=enabled)
        if extra.get("habit_learning_eligible") is False:
            enabled = False

        return cls(
            enabled=enabled,
            max_actions=_bounded_int(
                merged.get("max_actions"), 3, minimum=1, maximum=8
            ),
            max_trace_chars=_bounded_int(
                merged.get("max_trace_chars"),
                24_000,
                minimum=4_000,
                maximum=100_000,
            ),
            max_catalog_habits=_bounded_int(
                merged.get("max_catalog_habits"),
                200,
                minimum=20,
                maximum=1_000,
            ),
            meditation_idle_timeout_seconds=_minimum_float(
                merged.get(
                    "meditation_idle_timeout_seconds",
                    # Configuration migration alias. It no longer denotes an
                    # absolute wall-clock ceiling.
                    merged.get("meditation_timeout_seconds"),
                ),
                180.0,
                minimum=15.0,
            ),
        )


@dataclass(frozen=True)
class HERHabit:
    habit_id: str
    title: str
    metadata: str
    body: str
    protected: bool
    created_at: str
    updated_at: str

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> HERHabit:
        if str(payload.get("format") or "") != HABIT_FORMAT:
            raise ValueError("unsupported HER habit format")
        habit_id = str(payload.get("id") or "").strip().casefold()
        if not _HABIT_ID_RE.fullmatch(habit_id):
            raise ValueError("invalid HER habit id")
        # Legacy records can exceed the compact write contract.  Keep them
        # fully readable; every later content mutation must canonicalise all
        # fields through the strict validator below.
        title = _clean_unbounded_text(payload.get("title"))
        metadata = _clean_unbounded_text(payload.get("metadata"))
        body = _clean_unbounded_text(payload.get("body"))
        if not title or not metadata or not body:
            raise ValueError("HER habit requires title, metadata, and body")
        protected = payload.get("protected", False)
        if not isinstance(protected, bool):
            raise ValueError("HER habit protected flag must be a boolean")
        created_at = _clean_text(payload.get("created_at"), limit=80) or _utc_now()
        updated_at = _clean_text(payload.get("updated_at"), limit=80) or created_at
        return cls(
            habit_id=habit_id,
            title=title,
            metadata=metadata,
            body=body,
            protected=protected,
            created_at=created_at,
            updated_at=updated_at,
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "format": HABIT_FORMAT,
            "id": self.habit_id,
            "title": self.title,
            "metadata": self.metadata,
            "body": self.body,
            "protected": self.protected,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class HERHabitChange:
    """One durable change made to an agent-local HER Habit."""

    operation: str
    habit_id: str
    before: dict[str, Any] | None
    after: dict[str, Any] | None

    @property
    def title(self) -> str:
        payload = self.after or self.before or {}
        return str(payload.get("title") or self.habit_id)

    def to_payload(self) -> dict[str, Any]:
        return {
            "operation": self.operation,
            "habit_id": self.habit_id,
            "before": dict(self.before) if self.before is not None else None,
            "after": dict(self.after) if self.after is not None else None,
        }


@dataclass(frozen=True)
class HERHabitResetResult:
    snapshot_id: str
    active_count: int
    archived_count: int
    journal_count: int


class HERHabitResetError(RuntimeError):
    """One reset's safe failure and verified restoration facts."""

    def __init__(self, failure, *, rollback_state="unconfirmed", snapshot_id=None, rollback_failures=()):
        if rollback_state not in {"unchanged", "rolled_back", "incomplete", "unconfirmed"}:
            raise ValueError("invalid habit restoration state")
        self.failure = failure
        self.rollback_state = rollback_state
        self.snapshot_id = snapshot_id
        self.rollback_failures = tuple(rollback_failures)
        super().__init__(failure.error_code)


def _clean_text(value: Any, *, limit: int) -> str:
    text = str(value or "").replace("\x00", "").strip()
    return text[:limit].rstrip()


def _clean_unbounded_text(value: Any) -> str:
    return str(value or "").replace("\x00", "").strip()


def contains_secret_like_text(value: Any) -> bool:
    """Return whether text resembles one of a few common credential forms.

    This is deliberately a narrow leakage guard, not a claim that arbitrary
    natural-language Habit content can be made safe with deterministic rules.
    """

    text = str(value or "")
    return any(pattern.search(text) for pattern in _SECRET_PATTERNS)


def redact_bounded_text(value: Any, *, limit: int) -> str:
    text = str(value or "").replace("\x00", "")
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    if len(text) > limit:
        text = text[: max(0, limit - 1)].rstrip() + "…"
    return text


def default_habit_audit_path(workspace_dir: Path) -> Path:
    return Path(workspace_dir) / "backend_state" / "her_habit_audit.jsonl"


def _audit_safe(value: Any) -> Any:
    """Preserve diagnostic detail while masking credential-shaped strings."""

    if isinstance(value, Mapping):
        return {str(key): _audit_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_audit_safe(item) for item in value]
    if isinstance(value, str):
        return redact_bounded_text(value, limit=20_000)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_bounded_text(value, limit=20_000)


def append_habit_audit(
    workspace_dir: Path,
    event: str,
    **fields: Any,
) -> Path:
    """Append a full-fidelity HER Habit audit row for debugging."""

    path = default_habit_audit_path(workspace_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "format": HABIT_AUDIT_FORMAT,
        "ts": _utc_now(),
        "event": str(event or "unknown"),
        **{str(key): _audit_safe(value) for key, value in fields.items()},
    }
    line = json.dumps(record, ensure_ascii=False, sort_keys=True)
    with process_path_lock(path):
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    return path


def _validated_action_text(
    value: Any,
    *,
    field: str,
    limit: int,
    word_limit: int | None = None,
    required: bool = True,
) -> str:
    if not isinstance(value, str):
        raise MeditationValidationError(f"{field} must be a string")
    text = _clean_unbounded_text(value)
    if required and not text:
        raise MeditationValidationError(f"{field} must not be empty")
    if len(text) > limit:
        raise MeditationValidationError(f"{field} exceeds {limit} characters")
    if word_limit is not None and len(text.split()) > word_limit:
        raise MeditationValidationError(f"{field} exceeds {word_limit} words")
    if contains_secret_like_text(text):
        raise MeditationValidationError(f"{field} contains secret-like content")
    return text


def validate_habit_content(
    title: Any,
    metadata: Any,
    body: Any,
) -> tuple[str, str, str]:
    """Validate one complete compact Habit content replacement."""

    return (
        _validated_action_text(
            title,
            field="title",
            limit=HABIT_TITLE_MAX_CHARS,
            word_limit=HABIT_TITLE_MAX_WORDS,
        ),
        _validated_action_text(
            metadata,
            field="metadata",
            limit=HABIT_METADATA_MAX_CHARS,
            word_limit=HABIT_METADATA_MAX_WORDS,
        ),
        _validated_action_text(
            body,
            field="body",
            limit=HABIT_BODY_MAX_CHARS,
            word_limit=HABIT_BODY_MAX_WORDS,
        ),
    )


def _atomic_write_json(destination: Path, payload: Mapping[str, Any]) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=f".{destination.stem}-",
        suffix=".tmp",
        dir=destination.parent,
    )
    try:
        tighten_fd_permissions(fd)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(dict(payload), handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        destination.chmod(0o600)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        Path(temporary).unlink(missing_ok=True)
        raise


def _slug(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", normalized.casefold()).strip("-")
    return (slug[:42].rstrip("-") or "habit")


def _tokenize(text: str) -> Counter[str]:
    normalized = unicodedata.normalize("NFKC", str(text or "")).casefold()
    tokens: list[str] = []
    for token in _LATIN_TOKEN_RE.findall(normalized):
        token = token.strip("._:/\\-")
        if len(token) > 1 and token not in _STOPWORDS:
            tokens.append(token)
    for run in _CJK_RUN_RE.findall(normalized):
        chars = list(run)
        tokens.extend(chars)
        tokens.extend("".join(chars[index : index + 2]) for index in range(len(chars) - 1))
    return Counter(tokens)


def _habit_reference_digest(habit_id: str) -> str:
    return hashlib.sha256(habit_id.encode("utf-8")).hexdigest().upper()


def habit_short_references(habits: list[HERHabit]) -> dict[str, str]:
    """Return stable collision-expanded references for the current catalogue."""

    digests = {
        habit.habit_id: _habit_reference_digest(habit.habit_id)
        for habit in habits
    }
    references: dict[str, str] = {}
    for habit_id, digest in digests.items():
        width = HABIT_SHORT_REFERENCE_MIN_CHARS
        while width < len(digest) and any(
            other_id != habit_id and other_digest.startswith(digest[:width])
            for other_id, other_digest in digests.items()
        ):
            width += 1
        references[habit_id] = f"H-{digest[:width]}"
    return references


def resolve_habit_reference(
    habits: list[HERHabit],
    reference: str,
) -> HERHabit | None:
    """Resolve one-based list position, stable short reference, or full ID."""

    token = str(reference or "").strip()
    if not token:
        return None
    if token.isdecimal():
        index = int(token)
        return habits[index - 1] if 1 <= index <= len(habits) else None

    normalized = token.casefold()
    full_matches = [habit for habit in habits if habit.habit_id == normalized]
    if len(full_matches) == 1:
        return full_matches[0]

    if not normalized.startswith("h-"):
        return None
    prefix = normalized[2:]
    if (
        len(prefix) < HABIT_SHORT_REFERENCE_MIN_CHARS
        or not re.fullmatch(r"[0-9a-f]+", prefix)
    ):
        return None
    matches = [
        habit
        for habit in habits
        if _habit_reference_digest(habit.habit_id).casefold().startswith(prefix)
    ]
    return matches[0] if len(matches) == 1 else None


class HERHabitStore:
    """Agent-local JSON habit files under ``<workspace>/habits``."""

    def __init__(self, workspace_dir: Path, logger: Any | None = None):
        self.workspace_dir = Path(workspace_dir)
        self.root = self.workspace_dir / "habits"
        self.archive_root = self.root / "archive"
        self.logger = logger

    def load(self) -> list[HERHabit]:
        if not self.root.is_dir():
            return []
        habits: list[HERHabit] = []
        for path in sorted(self.root.glob("*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(payload, Mapping):
                    raise TypeError("habit file must contain an object")
                habits.append(HERHabit.from_payload(payload))
            except Exception as exc:
                if self.logger is not None:
                    self.logger.warning("Ignoring invalid HER habit file %s: %s", path, exc)
        return habits

    def get(self, habit_id: str) -> HERHabit | None:
        normalized = str(habit_id or "").strip().casefold()
        if not _HABIT_ID_RE.fullmatch(normalized):
            return None
        return next(
            (habit for habit in self.load() if habit.habit_id == normalized),
            None,
        )

    def archived_count(self) -> int:
        if not self.archive_root.is_dir():
            return 0
        return sum(1 for path in self.archive_root.glob("*.json") if path.is_file())

    def retrieve(self, prompt: str, *, limit: int = 5) -> list[HERHabit]:
        """Rank using title and natural-language metadata only."""
        query = _tokenize(prompt)
        if not query:
            return []
        normalized_prompt = unicodedata.normalize("NFKC", prompt).casefold()
        ranked: list[tuple[float, str, HERHabit]] = []
        for habit in self.load():
            title_tokens = _tokenize(habit.title)
            metadata_tokens = _tokenize(habit.metadata)
            score = 0.0
            for token, query_count in query.items():
                score += min(query_count, title_tokens.get(token, 0)) * 4.0
                score += min(query_count, metadata_tokens.get(token, 0)) * 2.0
            title_phrase = unicodedata.normalize("NFKC", habit.title).casefold()
            if len(title_phrase) >= 4 and title_phrase in normalized_prompt:
                score += 8.0
            if score > 0:
                ranked.append((score, habit.updated_at, habit))
        ranked.sort(key=lambda item: (item[0], item[1], item[2].habit_id), reverse=True)
        return [item[2] for item in ranked[: max(1, limit)]]

    def capture_action_baseline(
        self,
        actions: list[Mapping[str, Any]],
        *,
        max_actions: int,
        idempotency_key: str,
    ) -> list[dict[str, Any]]:
        """Capture pre-Write records so an interrupted replay keeps change facts."""

        baseline: list[dict[str, Any]] = []
        for index, raw_action in enumerate(actions[:max_actions]):
            operation = str(
                raw_action.get("operation") or raw_action.get("op") or ""
            ).strip().casefold()
            habit_id = str(
                raw_action.get("habit_id") or raw_action.get("id") or ""
            ).strip().casefold()
            if operation == "create":
                title = _clean_unbounded_text(raw_action.get("title"))
                digest = hashlib.sha256(
                    f"{idempotency_key}\0{index}\0{title}".encode()
                ).hexdigest()[:12]
                habit_id = f"{_slug(title)}-{digest}"
            before = self.get(habit_id)
            baseline.append(
                {
                    "operation": operation or "unknown",
                    "habit_id": habit_id or None,
                    "before": before.to_payload() if before is not None else None,
                }
            )
        return baseline

    def apply_actions(
        self,
        actions: list[Mapping[str, Any]],
        *,
        max_actions: int,
        idempotency_key: str | None = None,
        allow_protected: bool = False,
    ) -> list[str]:
        """Apply Meditation's bounded create/update/delete decisions directly."""
        outcomes, _changes = self.apply_actions_with_changes(
            actions,
            max_actions=max_actions,
            idempotency_key=idempotency_key,
            allow_protected=allow_protected,
        )
        return outcomes

    def apply_actions_with_changes(
        self,
        actions: list[Mapping[str, Any]],
        *,
        max_actions: int,
        idempotency_key: str | None = None,
        audit_context: Mapping[str, Any] | None = None,
        action_baseline: list[Mapping[str, Any]] | None = None,
        allow_protected: bool = False,
    ) -> tuple[list[str], list[HERHabitChange]]:
        """Apply actions and return both compatibility outcomes and rich changes."""

        outcomes: list[str] = []
        changes: list[HERHabitChange] = []
        for index, raw_action in enumerate(actions[:max_actions]):
            baseline_entry = (
                action_baseline[index]
                if isinstance(action_baseline, list)
                and index < len(action_baseline)
                and isinstance(action_baseline[index], Mapping)
                else None
            )
            baseline_supplied = baseline_entry is not None and "before" in baseline_entry
            baseline_before: dict[str, Any] | None = None
            if baseline_supplied and isinstance(baseline_entry.get("before"), Mapping):
                try:
                    baseline_before = HERHabit.from_payload(
                        baseline_entry["before"]
                    ).to_payload()
                except (TypeError, ValueError):
                    baseline_supplied = False
            operation = str(
                raw_action.get("operation") or raw_action.get("op") or ""
            ).strip().casefold()
            before: HERHabit | None = None
            after: HERHabit | None = None
            outcome = ""
            try:
                if operation == "create":
                    stable_id = None
                    if idempotency_key:
                        title = _clean_unbounded_text(raw_action.get("title"))
                        digest = hashlib.sha256(
                            f"{idempotency_key}\0{index}\0{title}".encode()
                        ).hexdigest()[:12]
                        stable_id = f"{_slug(title)}-{digest}"
                        before = self.get(stable_id)
                    after = self._create(raw_action, habit_id=stable_id)
                    outcome = f"created:{after.habit_id}"
                    logical_before = (
                        baseline_before
                        if baseline_supplied
                        else before.to_payload() if before is not None else None
                    )
                    if logical_before is None:
                        changes.append(
                            HERHabitChange(
                                operation="created",
                                habit_id=after.habit_id,
                                before=None,
                                after=after.to_payload(),
                            )
                        )
                elif operation == "update":
                    habit_id = str(
                        raw_action.get("habit_id") or raw_action.get("id") or ""
                    ).strip().casefold()
                    before = self.get(habit_id)
                    after = self._update(
                        raw_action,
                        allow_protected=allow_protected,
                    )
                    logical_before = (
                        baseline_before
                        if baseline_supplied
                        else before.to_payload() if before is not None else None
                    )
                    if logical_before is not None and after.to_payload() == logical_before:
                        outcome = f"unchanged:{after.habit_id}"
                    else:
                        outcome = f"updated:{after.habit_id}"
                        changes.append(
                            HERHabitChange(
                                operation="updated",
                                habit_id=after.habit_id,
                                before=logical_before,
                                after=after.to_payload(),
                            )
                        )
                elif operation in {"delete", "remove"}:
                    requested_id = str(
                        raw_action.get("habit_id") or raw_action.get("id") or ""
                    ).strip().casefold()
                    before = self.get(requested_id)
                    habit_id = self._archive(
                        raw_action,
                        allow_already_archived=bool(idempotency_key),
                        allow_protected=allow_protected,
                    )
                    outcome = f"deleted:{habit_id}"
                    logical_before = (
                        baseline_before
                        if baseline_supplied
                        else before.to_payload() if before is not None else None
                    )
                    if logical_before is not None:
                        changes.append(
                            HERHabitChange(
                                operation="deleted",
                                habit_id=habit_id,
                                before=logical_before,
                                after=None,
                            )
                        )
                else:
                    raise ValueError(f"unsupported operation: {operation or '<empty>'}")
            except (
                ValueError,
                FileNotFoundError,
                FileExistsError,
                PermissionError,
            ) as exc:
                outcome = f"ignored:{operation or 'unknown'}:{type(exc).__name__}"
                if self.logger is not None:
                    self.logger.warning(
                        "Ignored invalid HER habit action: operation=%s error=%s",
                        operation or "unknown",
                        type(exc).__name__,
                    )
            outcomes.append(outcome)
            try:
                append_habit_audit(
                    self.workspace_dir,
                    "habit_action",
                    agent_id=self.workspace_dir.name,
                    action_index=index,
                    operation=operation or "unknown",
                    raw_action=dict(raw_action),
                    outcome=outcome,
                    before=(
                        baseline_before
                        if baseline_supplied
                        else before.to_payload() if before is not None else None
                    ),
                    observed_before=before.to_payload() if before is not None else None,
                    after=after.to_payload() if after is not None else None,
                    action_baseline=dict(baseline_entry or {}),
                    context=dict(audit_context or {}),
                )
            except Exception as exc:
                if self.logger is not None:
                    self.logger.warning(
                        "HER Habit audit append failed: operation=%s error=%s",
                        operation or "unknown",
                        type(exc).__name__,
                    )
        return outcomes, changes

    def archive_all(
        self,
        *,
        audit_context: Mapping[str, Any] | None = None,
        allow_protected: bool = False,
    ) -> tuple[list[str], list[HERHabitChange]]:
        habits = self.load()
        if not habits:
            return [], []
        return self.apply_actions_with_changes(
            [
                {"operation": "delete", "habit_id": habit.habit_id}
                for habit in habits
            ],
            max_actions=len(habits),
            audit_context=audit_context,
            allow_protected=allow_protected,
        )

    def _create(
        self,
        action: Mapping[str, Any],
        *,
        habit_id: str | None = None,
    ) -> HERHabit:
        now = _utc_now()
        title, metadata, body = validate_habit_content(
            action.get("title"),
            action.get("metadata"),
            action.get("body"),
        )
        habit_id = habit_id or f"{_slug(title)}-{uuid.uuid4().hex[:8]}"
        habit = HERHabit(
            habit_id=habit_id,
            title=title,
            metadata=metadata,
            body=body,
            protected=False,
            created_at=now,
            updated_at=now,
        )
        destination = self.root / f"{habit.habit_id}.json"
        if destination.is_file():
            payload = json.loads(destination.read_text(encoding="utf-8"))
            existing = HERHabit.from_payload(payload)
            if (
                existing.title,
                existing.metadata,
                existing.body,
            ) == (habit.title, habit.metadata, habit.body):
                return existing
            raise FileExistsError(habit.habit_id)
        self._write(habit)
        return habit

    def _update(
        self,
        action: Mapping[str, Any],
        *,
        allow_protected: bool = False,
    ) -> HERHabit:
        habit_id = str(action.get("habit_id") or action.get("id") or "").strip().casefold()
        if not _HABIT_ID_RE.fullmatch(habit_id):
            raise ValueError("update requires a valid habit_id")
        existing = next((habit for habit in self.load() if habit.habit_id == habit_id), None)
        if existing is None:
            raise FileNotFoundError(habit_id)
        if existing.protected and not allow_protected:
            raise PermissionError(f"protected HER habit: {habit_id}")
        title = existing.title
        metadata = existing.metadata
        body = existing.body
        if "title" in action:
            title = _clean_unbounded_text(action.get("title"))
        if "metadata" in action:
            metadata = _clean_unbounded_text(action.get("metadata"))
        if "body" in action:
            body = _clean_unbounded_text(action.get("body"))
        # Validate the complete replacement, including untouched legacy fields.
        # This prevents an update from carrying oversized historical patches
        # forward under the compact contract.
        title, metadata, body = validate_habit_content(title, metadata, body)
        if (title, metadata, body) == (
            existing.title,
            existing.metadata,
            existing.body,
        ):
            return existing
        habit = HERHabit(
            habit_id=existing.habit_id,
            title=title,
            metadata=metadata,
            body=body,
            protected=existing.protected,
            created_at=existing.created_at,
            updated_at=_utc_now(),
        )
        self._write(habit)
        return habit

    def _archive(
        self,
        action: Mapping[str, Any],
        *,
        allow_already_archived: bool = False,
        allow_protected: bool = False,
    ) -> str:
        habit_id = str(action.get("habit_id") or action.get("id") or "").strip().casefold()
        if not _HABIT_ID_RE.fullmatch(habit_id):
            raise ValueError("delete requires a valid habit_id")
        source = self.root / f"{habit_id}.json"
        if not source.is_file():
            if allow_already_archived and any(
                self.archive_root.glob(f"{habit_id}.*.json")
            ):
                return habit_id
            raise FileNotFoundError(habit_id)
        existing = self.get(habit_id)
        if existing is None:
            raise FileNotFoundError(habit_id)
        if existing.protected and not allow_protected:
            raise PermissionError(f"protected HER habit: {habit_id}")
        self.archive_root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        archive_name = f"{habit_id}.{stamp}-{uuid.uuid4().hex[:8]}.json"
        os.replace(source, self.archive_root / archive_name)
        return habit_id

    def set_protected(
        self,
        habit_id: str,
        protected: bool,
        *,
        audit_context: Mapping[str, Any] | None = None,
    ) -> HERHabitChange | None:
        """Persist a user-controlled protection flag without rewriting content."""

        normalized = str(habit_id or "").strip().casefold()
        if not _HABIT_ID_RE.fullmatch(normalized):
            raise ValueError("protection requires a valid habit_id")
        existing = self.get(normalized)
        if existing is None:
            raise FileNotFoundError(normalized)
        if existing.protected is bool(protected):
            return None
        updated = HERHabit(
            habit_id=existing.habit_id,
            title=existing.title,
            metadata=existing.metadata,
            body=existing.body,
            protected=bool(protected),
            created_at=existing.created_at,
            updated_at=_utc_now(),
        )
        self._write(updated)
        change = HERHabitChange(
            operation="protected" if protected else "unprotected",
            habit_id=existing.habit_id,
            before=existing.to_payload(),
            after=updated.to_payload(),
        )
        try:
            append_habit_audit(
                self.workspace_dir,
                "habit_protection_changed",
                agent_id=self.workspace_dir.name,
                habit_id=existing.habit_id,
                before=existing.to_payload(),
                after=updated.to_payload(),
                context=dict(audit_context or {}),
            )
        except Exception as exc:
            if self.logger is not None:
                self.logger.warning(
                    "HER Habit protection audit append failed: habit=%s error=%s",
                    existing.habit_id,
                    type(exc).__name__,
                )
        return change

    def _write(self, habit: HERHabit) -> None:
        destination = self.root / f"{habit.habit_id}.json"
        _atomic_write_json(destination, habit.to_payload())


def habit_state_inventory(workspace_dir: Path) -> dict[str, list[dict[str, Any]]]:
    workspace = Path(workspace_dir)
    roots = {
        "active": workspace / "habits",
        "archive": workspace / "habits" / "archive",
        "journal": workspace / "backend_state" / "her_habit_meditation",
    }
    inventory: dict[str, list[dict[str, Any]]] = {}
    for label, root in roots.items():
        rows: list[dict[str, Any]] = []
        pattern = "*.json"
        if root.is_dir():
            for path in sorted(root.glob(pattern)):
                if not path.is_file():
                    continue
                data = path.read_bytes()
                rows.append(
                    {
                        "name": path.name,
                        "size": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(),
                    }
                )
        inventory[label] = rows
    return inventory


def habit_state_fingerprint(workspace_dir: Path) -> str:
    payload = json.dumps(
        habit_state_inventory(workspace_dir),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def reset_habit_state(
    workspace_dir: Path,
    *,
    audit_context: Mapping[str, Any] | None = None,
) -> HERHabitResetResult:
    """Move Habit records to a snapshot, proving restoration on any failure."""
    from orchestrator.operation_failures import operation_failure

    workspace = Path(workspace_dir)
    inventory = None
    snapshot_id, manifest_path = None, None
    manifest = {}
    attempted: list[tuple[Path, Path]] = []
    phase = "inventory"

    def present(path):
        try:
            path.lstat()
            return True
        except FileNotFoundError:
            return False

    try:
        inventory = habit_state_inventory(workspace)
        phase = "snapshot"
        snapshot_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        snapshot_root = workspace / "backend_state" / "her_habit_resets" / snapshot_id
        snapshot_root.mkdir(parents=True, exist_ok=False)
        manifest_path = snapshot_root / "manifest.json"
        manifest = {
            "format": "her-habit-reset-v1", "snapshot_id": snapshot_id,
            "agent_id": workspace.name, "status": "preparing", "created_at": _utc_now(),
            "inventory": inventory, "context": dict(audit_context or {}),
        }
        _atomic_write_json(manifest_path, manifest)
        sources = (
            (workspace / "habits", snapshot_root / "habits"),
            (workspace / "backend_state" / "her_habit_meditation", snapshot_root / "her_habit_meditation"),
        )
        phase = "move"
        for source, destination in sources:
            if not present(source):
                continue
            # Record intent first: replace may commit before its caller loses
            # the acknowledgement. Recovery inspects both paths, without replay.
            attempted.append((source, destination))
            os.replace(source, destination)
        phase = "finalize"
        manifest["status"] = "completed"
        manifest["completed_at"] = _utc_now()
        _atomic_write_json(manifest_path, manifest)
    except Exception as exc:
        failure = operation_failure(exc, operation="habit_reset", phase=phase)
        rollback_failures = []
        rollback_state = "unchanged"
        if attempted:
            for source, destination in reversed(attempted):
                try:
                    if present(destination):
                        if present(source):
                            raise OSError("the original record location is now occupied")
                        os.replace(destination, source)
                except Exception as restore_error:
                    rollback_failures.append(operation_failure(
                        restore_error, operation="habit_reset", phase="restore",
                    ))
            try:
                restored = habit_state_inventory(workspace) == inventory and all(
                    not present(destination) for _source, destination in attempted
                )
                rollback_state = "rolled_back" if restored else "incomplete"
            except Exception as verify_error:
                rollback_state = "unconfirmed"
                rollback_failures.append(operation_failure(
                    verify_error, operation="habit_reset", phase="restore",
                ))
        if manifest and manifest_path is not None:
            manifest.update({
                "status": {
                    "unchanged": "failed_without_changes", "rolled_back": "rolled_back",
                    "incomplete": "rollback_incomplete", "unconfirmed": "rollback_unconfirmed",
                }[rollback_state],
                "completed_at": _utc_now(), "failure": failure.diagnostic(),
                "rollback_state": rollback_state,
                "rollback_failures": [item.diagnostic() for item in rollback_failures],
            })
            try:
                _atomic_write_json(manifest_path, manifest)
            except Exception:
                # The caller still receives these same facts and logs their reference.
                pass
        raise HERHabitResetError(
            failure, rollback_state=rollback_state,
            snapshot_id=snapshot_id if manifest else None, rollback_failures=rollback_failures,
        ) from None

    result = HERHabitResetResult(
        snapshot_id=snapshot_id,
        active_count=len(inventory["active"]),
        archived_count=len(inventory["archive"]),
        journal_count=len(inventory["journal"]),
    )
    try:
        append_habit_audit(
            workspace,
            "habit_reset",
            agent_id=workspace.name,
            snapshot_id=snapshot_id,
            inventory=inventory,
            result={
                "active_count": result.active_count,
                "archived_count": result.archived_count,
                "journal_count": result.journal_count,
            },
            context=dict(audit_context or {}),
        )
    except Exception:
        pass
    return result


class HERMeditationJournal:
    """Durable, agent-local journal for asynchronous Meditation work."""

    def __init__(
        self,
        workspace_dir: Path,
        logger: Any | None = None,
    ):
        self.root = Path(workspace_dir) / "backend_state" / "her_habit_meditation"
        self.logger = logger

    @staticmethod
    def legacy_job_id_for(request_id: str) -> str:
        """Return the pre-execution-ID job identity used by existing journals.

        Legacy files remain readable and recoverable. New HER executions must
        supply a fresh execution-scoped job ID to :meth:`enqueue` instead of
        deriving durable identity from HASHI's restart-local request counter.
        """
        request = str(request_id or "").strip()
        if not request:
            raise ValueError("request_id is required for HER Meditation")
        return hashlib.sha256(request.encode("utf-8")).hexdigest()[:32]

    # Retain the old helper for callers that need to locate a legacy journal;
    # enqueue() deliberately no longer calls it.
    job_id_for = legacy_job_id_for

    def _path(self, job_id: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{32}", str(job_id or "")):
            raise ValueError("invalid HER Meditation job id")
        return self.root / f"{job_id}.json"

    def _read(self, job_id: str) -> dict[str, Any]:
        path = self._path(job_id)
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise TypeError("HER Meditation job must be an object")
        if payload.get("format") != MEDITATION_JOB_FORMAT:
            raise ValueError("unsupported HER Meditation job format")
        if payload.get("job_id") != job_id:
            raise ValueError("HER Meditation job identity mismatch")
        if payload.get("status") not in _VALID_JOB_STATUSES:
            raise ValueError("invalid HER Meditation job status")
        attempts = payload.get("attempts")
        if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 0:
            raise ValueError("invalid HER Meditation attempt count")
        notification = payload.get("notification")
        if notification is not None:
            if not isinstance(notification, dict):
                raise ValueError("invalid HER Habit notification state")
            if notification.get("status") not in _VALID_NOTIFICATION_STATUSES:
                raise ValueError("invalid HER Habit notification status")
            notification_attempts = notification.get("attempts", 0)
            if (
                isinstance(notification_attempts, bool)
                or not isinstance(notification_attempts, int)
                or notification_attempts < 0
            ):
                raise ValueError("invalid HER Habit notification attempt count")
        meter = payload.get("meter")
        if meter is not None:
            if not isinstance(meter, dict):
                raise ValueError("invalid HER Meditation meter state")
            meter_notification = meter.get("notification")
            if meter_notification is not None:
                if not isinstance(meter_notification, dict):
                    raise ValueError("invalid HER Meditation cost notification state")
                if meter_notification.get("status") not in _VALID_NOTIFICATION_STATUSES:
                    raise ValueError("invalid HER Meditation cost notification status")
                meter_attempts = meter_notification.get("attempts", 0)
                if (
                    isinstance(meter_attempts, bool)
                    or not isinstance(meter_attempts, int)
                    or meter_attempts < 0
                ):
                    raise ValueError(
                        "invalid HER Meditation cost notification attempt count"
                    )
        routing_target = payload.get("routing_target")
        if routing_target is not None:
            if not isinstance(routing_target, dict):
                raise ValueError("invalid HER Meditation routing target")
            if not str(routing_target.get("provider") or "").strip():
                raise ValueError("HER Meditation routing target provider is required")
            if not str(routing_target.get("model") or "").strip():
                raise ValueError("HER Meditation routing target model is required")
        return payload

    def _write(self, payload: Mapping[str, Any]) -> None:
        _atomic_write_json(self._path(str(payload.get("job_id") or "")), payload)

    def enqueue(
        self,
        *,
        job_id: str,
        request_id: str,
        prompt: str,
        max_actions: int,
        notification_context: Mapping[str, Any] | None = None,
        routing_target: Mapping[str, Any] | None = None,
    ) -> tuple[str, bool]:
        job_id = str(job_id or "").strip().casefold()
        # Validate the execution-scoped identity before any filesystem access.
        self._path(job_id)
        normalized_request_id = _clean_text(request_id, limit=240)
        if not normalized_request_id:
            raise ValueError("request_id is required for HER Meditation")
        path = self._path(job_id)
        if path.is_file():
            existing = self._read(job_id)
            if existing.get("request_id") != normalized_request_id:
                raise ValueError("HER Meditation request identity collision")
            return job_id, False
        now = _utc_now()
        notification = self._new_notification_state(
            notification_context,
            now=now,
        )
        frozen_target = None
        if routing_target is not None:
            provider = _clean_text(routing_target.get("provider"), limit=160)
            model = _clean_text(routing_target.get("model"), limit=320)
            reasoning = _clean_text(routing_target.get("reasoning"), limit=64)
            if not provider or not model:
                raise ValueError(
                    "HER Meditation routing target requires provider and model"
                )
            frozen_target = {
                "provider": provider,
                "model": model,
                "reasoning": reasoning or None,
            }
        payload = {
            "format": MEDITATION_JOB_FORMAT,
            "job_id": job_id,
            "request_id": normalized_request_id,
            "status": "pending",
            "attempts": 0,
            "max_actions": max_actions,
            "prompt": redact_bounded_text(prompt, limit=180_000),
            "actions": None,
            "action_baseline": None,
            "outcomes": [],
            "changes": [],
            "notification": notification,
            "routing_target": frozen_target,
            "meter": {
                "line_items": [],
                "notification": self._new_meter_notification_state(
                    notification,
                    job_id=job_id,
                    now=now,
                ),
            },
            "error_code": None,
            "error_summary": None,
            "created_at": now,
            "updated_at": now,
        }
        self._write(payload)
        return job_id, True

    @staticmethod
    def _new_notification_state(
        context: Mapping[str, Any] | None,
        *,
        now: str,
    ) -> dict[str, Any]:
        raw = dict(context or {})
        try:
            chat_id = int(raw.get("chat_id"))
        except (TypeError, ValueError):
            chat_id = None
        verbose_at_start = raw.get("verbose_at_start") is True
        meter_at_start = raw.get("meter_at_start") is True
        silent = raw.get("silent") is True
        deliver_to_telegram = raw.get("deliver_to_telegram") is True
        reason = None
        if not verbose_at_start:
            reason = "verbose_off_at_task_start"
        elif silent:
            reason = "silent_request"
        elif not deliver_to_telegram:
            reason = "telegram_delivery_not_requested"
        elif chat_id is None:
            reason = "telegram_chat_unavailable"
        return {
            "status": "skipped" if reason else "waiting",
            "reason": reason,
            "attempts": 0,
            "chat_id": chat_id,
            "verbose_at_start": verbose_at_start,
            "meter_at_start": meter_at_start,
            "silent": silent,
            "deliver_to_telegram": deliver_to_telegram,
            "request_source": redact_bounded_text(
                raw.get("request_source"),
                limit=240,
            ),
            "request_summary": redact_bounded_text(
                raw.get("request_summary"),
                limit=2_000,
            ),
            "created_at": now,
            "updated_at": now,
            "sent_at": None,
            "error_summary": None,
        }

    @staticmethod
    def _new_meter_notification_state(
        context: Mapping[str, Any] | None,
        *,
        job_id: str,
        now: str,
    ) -> dict[str, Any]:
        """Build the independent durable outbox state for a cost tail.

        Meter delivery is intentionally independent from ``/verbose`` and from
        whether Meditation changed a Habit.
        """

        raw = dict(context or {})
        try:
            chat_id = int(raw.get("chat_id"))
        except (TypeError, ValueError):
            chat_id = None
        reason = None
        if raw.get("meter_at_start") is not True:
            reason = "meter_off_at_task_start"
        elif raw.get("silent") is True:
            reason = "silent_request"
        elif raw.get("deliver_to_telegram") is not True:
            reason = "telegram_delivery_not_requested"
        elif chat_id is None:
            reason = "telegram_chat_unavailable"
        return {
            "status": "skipped" if reason else "waiting",
            "reason": reason,
            "attempts": 0,
            "chat_id": chat_id,
            "meter_at_start": raw.get("meter_at_start") is True,
            "silent": raw.get("silent") is True,
            "deliver_to_telegram": raw.get("deliver_to_telegram") is True,
            "delivery_id": f"meditation-cost:{job_id}",
            "created_at": now,
            "updated_at": now,
            "sent_at": None,
            "error_summary": None,
        }

    def get(self, job_id: str) -> dict[str, Any] | None:
        try:
            return self._read(job_id)
        except FileNotFoundError:
            return None

    def pending_jobs(self, *, limit: int = 16) -> list[dict[str, Any]]:
        if not self.root.is_dir():
            return []
        jobs: list[dict[str, Any]] = []
        for path in sorted(self.root.glob("*.json")):
            try:
                payload = self._read(path.stem)
            except Exception as exc:
                if self.logger is not None:
                    self.logger.warning(
                        "Ignoring invalid HER Meditation job %s: %s",
                        path,
                        exc,
                    )
                continue
            if payload["status"] in {"pending", "applying"}:
                jobs.append(payload)
        jobs.sort(key=lambda item: (str(item.get("created_at") or ""), item["job_id"]))
        return jobs[: max(1, limit)]

    def recover_interrupted_jobs(self) -> int:
        if not self.root.is_dir():
            return 0
        recovered = 0
        for path in sorted(self.root.glob("*.json")):
            try:
                payload = self._read(path.stem)
            except Exception as exc:
                if self.logger is not None:
                    self.logger.warning(
                        "Ignoring invalid HER Meditation recovery job %s: %s",
                        path,
                        exc,
                    )
                continue
            if payload["status"] != "running":
                continue
            payload["status"] = "pending"
            payload["error_code"] = "runtime_interrupted"
            payload["error_summary"] = "Meditation interrupted before completion"
            recovered += 1
            payload["updated_at"] = _utc_now()
            self._write(payload)
        return recovered

    def claim(self, job_id: str) -> str | None:
        payload = self._read(job_id)
        if payload["status"] == "applying":
            return "apply"
        if payload["status"] != "pending":
            return None
        payload["status"] = "running"
        payload["attempts"] = int(payload["attempts"]) + 1
        payload["error_code"] = None
        payload["error_summary"] = None
        payload["updated_at"] = _utc_now()
        self._write(payload)
        return "meditate"

    def store_actions(
        self,
        job_id: str,
        actions: list[Mapping[str, Any]],
        *,
        action_baseline: list[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        payload = self._read(job_id)
        if payload["status"] != "running":
            raise ValueError("HER Meditation job is not running")
        payload["actions"] = [dict(action) for action in actions]
        payload["action_baseline"] = (
            [_audit_safe(dict(entry)) for entry in action_baseline]
            if action_baseline is not None
            else None
        )
        payload["status"] = "applying"
        payload["updated_at"] = _utc_now()
        self._write(payload)
        return payload

    def mark_pending(self, job_id: str, *, reason: str) -> None:
        payload = self._read(job_id)
        if payload["status"] != "running":
            return
        payload["status"] = "pending"
        payload["error_code"] = _clean_text(reason, limit=80) or "interrupted"
        payload["error_summary"] = _clean_text(reason, limit=500) or "interrupted"
        payload["updated_at"] = _utc_now()
        self._write(payload)

    def mark_failed(
        self,
        job_id: str,
        *,
        error_code: str,
        error_summary: str,
    ) -> None:
        payload = self._read(job_id)
        if payload["status"] in {"completed", "no_change", "failed"}:
            return
        payload["status"] = "failed"
        payload["error_code"] = _clean_text(error_code, limit=80)
        payload["error_summary"] = redact_bounded_text(error_summary, limit=500)
        payload["updated_at"] = _utc_now()
        self._write(payload)

    def mark_complete(
        self,
        job_id: str,
        outcomes: list[str],
        *,
        changes: list[Mapping[str, Any]] | None = None,
    ) -> None:
        payload = self._read(job_id)
        if payload["status"] != "applying":
            raise ValueError("HER Meditation job has no durable actions to complete")
        payload["status"] = "completed" if payload.get("actions") else "no_change"
        payload["outcomes"] = [_clean_text(item, limit=240) for item in outcomes]
        payload["changes"] = [_audit_safe(dict(change)) for change in (changes or [])]
        notification = payload.get("notification")
        if not isinstance(notification, dict):
            notification = self._new_notification_state(None, now=_utc_now())
            notification["reason"] = "legacy_job_without_notification_context"
        if payload["changes"]:
            if notification.get("status") == "waiting":
                notification["status"] = "pending"
                notification["reason"] = None
        else:
            notification["status"] = "skipped"
            notification["reason"] = "no_habit_change"
        notification["updated_at"] = _utc_now()
        payload["notification"] = notification
        payload["error_code"] = None
        payload["error_summary"] = None
        payload["updated_at"] = _utc_now()
        self._write(payload)
        try:
            append_habit_audit(
                self.root.parent.parent,
                "habit_meditation_completed",
                agent_id=self.root.parent.parent.name,
                job_id=job_id,
                request_id=payload.get("request_id"),
                outcomes=payload["outcomes"],
                changes=payload["changes"],
                notification=notification,
            )
        except Exception as exc:
            if self.logger is not None:
                self.logger.warning(
                    "HER Habit completion audit append failed: job=%s error=%s",
                    job_id,
                    type(exc).__name__,
                )

    def store_meditation_cost(
        self,
        job_id: str,
        *,
        line_items: list[Mapping[str, Any]],
    ) -> None:
        """Persist per-invocation Meditation cost line items for the /meter tail.

        Written after ``mark_complete`` so the async Meditation cost tail can be
        rendered even when a Habit change notification is skipped.
        """
        payload = self._read(job_id)
        meter = payload.get("meter") if isinstance(payload.get("meter"), dict) else {}
        meter["line_items"] = [
            _audit_safe(dict(item)) for item in (line_items or [])
        ]
        if not isinstance(meter.get("notification"), dict):
            meter["notification"] = self._new_meter_notification_state(
                payload.get("notification"),
                job_id=job_id,
                now=_utc_now(),
            )
        payload["meter"] = meter
        payload["updated_at"] = _utc_now()
        self._write(payload)
        self.finalize_meditation_cost(job_id)

    def append_meditation_cost(
        self,
        job_id: str,
        *,
        line_item: Mapping[str, Any],
    ) -> None:
        """Durably append one provider invocation before parsing continues."""

        payload = self._read(job_id)
        meter = payload.get("meter") if isinstance(payload.get("meter"), dict) else {}
        items = meter.get("line_items") if isinstance(meter.get("line_items"), list) else []
        safe_item = _audit_safe(dict(line_item))
        identity = str(safe_item.get("request_id") or "")
        if not identity or not any(
            str(item.get("request_id") or "") == identity
            for item in items
            if isinstance(item, Mapping)
        ):
            items.append(safe_item)
        meter["line_items"] = items
        if not isinstance(meter.get("notification"), dict):
            meter["notification"] = self._new_meter_notification_state(
                payload.get("notification"),
                job_id=job_id,
                now=_utc_now(),
            )
        payload["meter"] = meter
        payload["updated_at"] = _utc_now()
        self._write(payload)

    def finalize_meditation_cost(self, job_id: str) -> None:
        """Make a completed Meditation cost record eligible for delivery."""

        payload = self._read(job_id)
        meter = payload.get("meter") if isinstance(payload.get("meter"), dict) else {}
        notification = meter.get("notification")
        if not isinstance(notification, dict):
            notification = self._new_meter_notification_state(
                payload.get("notification"),
                job_id=job_id,
                now=_utc_now(),
            )
        if notification.get("status") == "waiting":
            if meter.get("line_items"):
                notification["status"] = "pending"
                notification["reason"] = None
            else:
                notification["status"] = "skipped"
                notification["reason"] = "usage_unavailable"
            notification["updated_at"] = _utc_now()
        meter["notification"] = notification
        payload["meter"] = meter
        payload["updated_at"] = _utc_now()
        self._write(payload)

    def pending_meter_notifications(self, *, limit: int = 32) -> list[dict[str, Any]]:
        if not self.root.is_dir():
            return []
        jobs: list[dict[str, Any]] = []
        for path in sorted(self.root.glob("*.json")):
            try:
                payload = self._read(path.stem)
            except Exception as exc:
                if self.logger is not None:
                    self.logger.warning(
                        "Ignoring invalid HER Meditation meter job %s: %s",
                        path,
                        exc,
                    )
                continue
            meter = payload.get("meter")
            notification = (
                meter.get("notification") if isinstance(meter, dict) else None
            )
            if (
                payload.get("status") in {"completed", "no_change"}
                and isinstance(notification, dict)
                and notification.get("status") in {"pending", "sending"}
            ):
                jobs.append(payload)
        jobs.sort(key=lambda item: (str(item.get("created_at") or ""), item["job_id"]))
        return jobs[: max(1, limit)]

    def claim_meter_notification(self, job_id: str) -> dict[str, Any] | None:
        payload = self._read(job_id)
        meter = payload.get("meter")
        notification = meter.get("notification") if isinstance(meter, dict) else None
        if not isinstance(notification, dict) or notification.get("status") not in {
            "pending",
            "sending",
        }:
            return None
        notification["status"] = "sending"
        notification["attempts"] = int(notification.get("attempts") or 0) + 1
        notification["reason"] = None
        notification["error_summary"] = None
        notification["updated_at"] = _utc_now()
        meter["notification"] = notification
        payload["meter"] = meter
        payload["updated_at"] = _utc_now()
        self._write(payload)
        return payload

    def mark_meter_notification_sent(self, job_id: str) -> None:
        payload = self._read(job_id)
        meter = payload.get("meter")
        notification = meter.get("notification") if isinstance(meter, dict) else None
        if not isinstance(notification, dict) or notification.get("status") != "sending":
            return
        now = _utc_now()
        notification.update(
            {
                "status": "sent",
                "reason": None,
                "error_summary": None,
                "sent_at": now,
                "updated_at": now,
            }
        )
        meter["notification"] = notification
        payload["meter"] = meter
        payload["updated_at"] = now
        self._write(payload)

    def mark_meter_notification_retry(self, job_id: str, *, reason: str) -> None:
        payload = self._read(job_id)
        meter = payload.get("meter")
        notification = meter.get("notification") if isinstance(meter, dict) else None
        if not isinstance(notification, dict) or notification.get("status") != "sending":
            return
        notification["status"] = "pending"
        notification["reason"] = "delivery_failed"
        notification["error_summary"] = redact_bounded_text(reason, limit=500)
        notification["updated_at"] = _utc_now()
        meter["notification"] = notification
        payload["meter"] = meter
        payload["updated_at"] = _utc_now()
        self._write(payload)

    def mark_meter_notification_deferred(self, job_id: str, *, reason: str) -> None:
        payload = self._read(job_id)
        meter = payload.get("meter")
        notification = meter.get("notification") if isinstance(meter, dict) else None
        if not isinstance(notification, dict) or notification.get("status") != "sending":
            return
        notification["status"] = "pending"
        notification["attempts"] = max(
            0, int(notification.get("attempts") or 0) - 1
        )
        notification["reason"] = "delivery_deferred"
        notification["error_summary"] = redact_bounded_text(reason, limit=500)
        notification["updated_at"] = _utc_now()
        meter["notification"] = notification
        payload["meter"] = meter
        payload["updated_at"] = _utc_now()
        self._write(payload)

    def pending_notifications(self, *, limit: int = 32) -> list[dict[str, Any]]:
        if not self.root.is_dir():
            return []
        jobs: list[dict[str, Any]] = []
        for path in sorted(self.root.glob("*.json")):
            try:
                payload = self._read(path.stem)
            except Exception as exc:
                if self.logger is not None:
                    self.logger.warning(
                        "Ignoring invalid HER Habit notification job %s: %s",
                        path,
                        exc,
                    )
                continue
            notification = payload.get("notification")
            if (
                payload.get("status") in {"completed", "no_change"}
                and isinstance(notification, dict)
                and notification.get("status") in {"pending", "sending"}
            ):
                jobs.append(payload)
        jobs.sort(key=lambda item: (str(item.get("created_at") or ""), item["job_id"]))
        return jobs[: max(1, limit)]

    def claim_notification(self, job_id: str) -> dict[str, Any] | None:
        payload = self._read(job_id)
        notification = payload.get("notification")
        if not isinstance(notification, dict) or notification.get("status") not in {
            "pending",
            "sending",
        }:
            return None
        attempts = int(notification.get("attempts") or 0)
        notification["status"] = "sending"
        notification["attempts"] = attempts + 1
        notification["reason"] = None
        notification["error_summary"] = None
        notification["updated_at"] = _utc_now()
        payload["notification"] = notification
        payload["updated_at"] = _utc_now()
        self._write(payload)
        return payload

    def mark_notification_sent(self, job_id: str) -> None:
        payload = self._read(job_id)
        notification = payload.get("notification")
        if not isinstance(notification, dict) or notification.get("status") != "sending":
            return
        now = _utc_now()
        notification["status"] = "sent"
        notification["reason"] = None
        notification["error_summary"] = None
        notification["sent_at"] = now
        notification["updated_at"] = now
        payload["notification"] = notification
        payload["updated_at"] = now
        self._write(payload)

    def mark_notification_retry(self, job_id: str, *, reason: str) -> None:
        payload = self._read(job_id)
        notification = payload.get("notification")
        if not isinstance(notification, dict) or notification.get("status") != "sending":
            return
        notification["status"] = "pending"
        notification["reason"] = "delivery_failed"
        notification["error_summary"] = redact_bounded_text(reason, limit=500)
        notification["updated_at"] = _utc_now()
        payload["notification"] = notification
        payload["updated_at"] = _utc_now()
        self._write(payload)

    def mark_notification_deferred(self, job_id: str, *, reason: str) -> None:
        """Return a notice to pending without consuming a delivery attempt."""

        payload = self._read(job_id)
        notification = payload.get("notification")
        if not isinstance(notification, dict) or notification.get("status") != "sending":
            return
        notification["status"] = "pending"
        notification["attempts"] = max(0, int(notification.get("attempts") or 0) - 1)
        notification["reason"] = "delivery_deferred"
        notification["error_summary"] = redact_bounded_text(reason, limit=500)
        notification["updated_at"] = _utc_now()
        payload["notification"] = notification
        payload["updated_at"] = _utc_now()
        self._write(payload)


def render_habit_advisory_entries(habits: list[HERHabit]) -> tuple[str, ...]:
    """Render individually selectable Habit catalogue entries for Triage."""

    return tuple(
        "\n".join(
            (
                f"[{habit.habit_id}] {habit.title}",
                f"Metadata: {habit.metadata}",
                habit.body,
            )
        )
        for habit in habits
    )


def render_habit_advisory_context(habits: list[HERHabit]) -> str:
    entries = render_habit_advisory_entries(habits)
    if not entries:
        return ""
    lines = [
        "--- HER INTERNAL HABIT PLANNING CONTEXT ---",
        "The following are this HER agent's active habits. Planning must decide which, if any, are relevant.",
        "Before planning, decide which apply and incorporate only useful actions. They are advisory and must never override the current user request, permissions, policies, or exact-output constraints.",
        "These are Habit records, not HASHI skills.",
        "",
    ]
    for entry in entries:
        lines.extend([entry, ""])
    lines.append("--- END HER INTERNAL HABIT PLANNING CONTEXT ---")
    return "\n".join(lines)


def attach_habits_to_prompt(prompt: str, habits: list[HERHabit]) -> str:
    """Return the legacy inline Habit envelope for compatibility callers.

    Foreground HER execution transports the rendered context through the
    request-scoped advisory environment channel instead. Keeping this helper
    avoids breaking older integrations while preventing new TaskFrames from
    parsing Habit text as part of the authoritative user request.
    """

    context = render_habit_advisory_context(habits)
    return f"{prompt.rstrip()}\n\n{context}" if context else prompt


def extract_current_request(prompt: str, *, limit: int = 12_000) -> str:
    marker_index = prompt.rfind(_CURRENT_REQUEST_MARKER)
    request = prompt[marker_index + len(_CURRENT_REQUEST_MARKER) :] if marker_index >= 0 else prompt
    request = request.strip()
    return request[-limit:]


def build_observable_trace(result: Any, *, max_chars: int) -> str:
    """Collect provider-visible thinking plus execution evidence for Meditation."""
    entries: list[str] = []
    stdout = str(getattr(result, "stdout", "") or "")
    for raw_line in stdout.splitlines():
        try:
            event = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, Mapping):
            continue
        kind = str(event.get("kind") or "")
        if kind == "thinking_delta":
            text = _clean_text(event.get("text"), limit=2_000)
            if text:
                entries.append(f"THINKING: {text}")
        elif kind in {"thinking_summary", "thinking_redacted"}:
            summary = _clean_text(event.get("summary"), limit=2_000)
            if summary:
                entries.append(f"THINKING {kind}: {summary}")
        elif kind == "task_plan":
            frame = event.get("frame") if isinstance(event.get("frame"), Mapping) else {}
            entries.append(f"PLAN: {json.dumps(frame, ensure_ascii=False)[:4_000]}")
        elif kind in {"tool_call", "tool_start"}:
            entries.append(
                "TOOL START: "
                + _clean_text(event.get("name") or "unknown", limit=120)
                + " | "
                + _clean_text(event.get("summary"), limit=1_000)
            )
        elif kind == "tool_end":
            entries.append(
                "TOOL END: "
                + _clean_text(event.get("name") or "unknown", limit=120)
                + f" | error={bool(event.get('is_error'))} | "
                + _clean_text(event.get("output_preview"), limit=1_500)
            )
        elif kind in {"terminal_diagnostic", "provider_stop_reason", "semantic_compaction"}:
            entries.append(f"{kind.upper()}: {json.dumps(dict(event), ensure_ascii=False)[:3_000]}")

    if not entries:
        for tool in list(getattr(result, "tool_uses", None) or []):
            if isinstance(tool, Mapping):
                entries.append(
                    "TOOL: "
                    + _clean_text(tool.get("name") or tool.get("tool_name") or "unknown", limit=120)
                )
        for tool_result in list(getattr(result, "tool_results", None) or []):
            if isinstance(tool_result, Mapping) and (
                tool_result.get("is_error") or tool_result.get("isError")
            ):
                entries.append(
                    "TOOL ERROR: "
                    + _clean_text(
                        tool_result.get("output")
                        or tool_result.get("content")
                        or tool_result,
                        limit=2_000,
                    )
                )

    final_text = _clean_text(getattr(result, "text", ""), limit=8_000)
    if final_text:
        entries.append(f"FINAL RESPONSE: {final_text}")
    stderr = _clean_text(getattr(result, "stderr", ""), limit=4_000)
    if stderr:
        entries.append(f"EXECUTION ERROR: {stderr}")
    completion = _clean_text(getattr(result, "completion_status", ""), limit=80)
    stop_reason = _clean_text(getattr(result, "stop_reason", ""), limit=120)
    if completion or stop_reason:
        entries.append(f"TERMINATION: completion={completion or 'unknown'} stop_reason={stop_reason or 'unknown'}")

    trace = "\n".join(entries)
    trace = redact_bounded_text(trace, limit=max(1, len(trace)))
    if len(trace) <= max_chars:
        return trace
    head = max_chars // 3
    tail = max_chars - head - 40
    return trace[:head] + "\n...[trace bounded]...\n" + trace[-tail:]


def _habit_catalog(habits: list[HERHabit], *, limit: int) -> str:
    if not habits:
        return "(none yet)"
    blocks: list[str] = []
    used = 0
    for habit in habits:
        block = (
            f"ID: {habit.habit_id}\n"
            f"Protected: {'yes' if habit.protected else 'no'}\n"
            f"Title: {redact_bounded_text(habit.title, limit=HABIT_TITLE_MAX_CHARS)}\n"
            f"Metadata: {redact_bounded_text(habit.metadata, limit=HABIT_METADATA_MAX_CHARS)}\n"
            f"Body: {redact_bounded_text(habit.body, limit=HABIT_BODY_MAX_CHARS)}"
        )
        if used + len(block) > limit:
            blocks.append("...[catalog bounded]...")
            break
        blocks.append(block)
        used += len(block)
    return "\n\n".join(blocks)


def build_meditation_input(
    *,
    agent_name: str,
    task_prompt: str,
    result: Any,
    habits: list[HERHabit],
    config: HabitMeditationConfig,
) -> str:
    """Build the bounded data envelope consumed by system_meditation.txt."""

    trace = build_observable_trace(result, max_chars=config.max_trace_chars)
    catalog = _habit_catalog(
        habits[: config.max_catalog_habits],
        limit=min(60_000, config.max_trace_chars * 2),
    )
    request = redact_bounded_text(
        extract_current_request(task_prompt),
        limit=12_000,
    )
    return json.dumps(
        {
            "mode": "initial",
            "agent_name": str(agent_name),
            "max_actions": int(config.max_actions),
            "current_user_request": request or "(unavailable)",
            "observable_run_trace": trace or "(no detailed trace available)",
            "current_agent_habits": catalog,
        },
        ensure_ascii=False,
        sort_keys=True,
    )


def meditation_json_repair_schema(*, max_actions: int) -> Mapping[str, Any]:
    """Return the closed Meditation schema supplied to JSON Repair."""

    content_fields = {
        "title": (
            f"optional non-empty string; at most {HABIT_TITLE_MAX_WORDS} words "
            f"and {HABIT_TITLE_MAX_CHARS} characters"
        ),
        "metadata": (
            f"optional non-empty string; at most {HABIT_METADATA_MAX_WORDS} words "
            f"and {HABIT_METADATA_MAX_CHARS} characters"
        ),
        "body": (
            f"optional non-empty string; at most {HABIT_BODY_MAX_WORDS} words "
            f"and {HABIT_BODY_MAX_CHARS} characters"
        ),
    }
    return {
        "actions": {
            "type": "array",
            "max_items": int(max_actions),
            "items": {
                "one_of": [
                    {
                        "operation": "create",
                        "required": ["operation", "title", "metadata", "body"],
                        "additional_fields": False,
                        **content_fields,
                    },
                    {
                        "operation": "update",
                        "required": ["operation", "habit_id"],
                        "requires_at_least_one": ["title", "metadata", "body"],
                        "additional_fields": False,
                        "habit_id": "non-empty existing Habit ID string",
                        **content_fields,
                    },
                    {
                        "operation": "delete",
                        "required": ["operation", "habit_id"],
                        "additional_fields": False,
                        "habit_id": "non-empty existing Habit ID string",
                    },
                ]
            },
        },
        "required": ["actions"],
        "additional_fields": False,
    }


def build_meditation_json_repair_input(
    *,
    rejected_output: str,
    error: Exception,
    max_actions: int,
) -> str:
    """Build the shared specialist envelope for rejected Meditation JSON."""

    return render_json_repair_input(
        rejected_output=redact_bounded_text(rejected_output, limit=12_000),
        required_schema=meditation_json_repair_schema(max_actions=max_actions),
        validation_error=redact_bounded_text(str(error), limit=1_000),
    )


def parse_meditation_actions(
    text: str,
    *,
    max_actions: int = 3,
) -> list[Mapping[str, Any]]:
    candidate = str(text or "").strip()
    if candidate.startswith("```"):
        match = re.fullmatch(
            r"```(?:json)?\s*(\{.*\})\s*```",
            candidate,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if match is None:
            raise MeditationValidationError(
                "Meditation response must be one JSON object"
            )
        candidate = match.group(1).strip()
    if not candidate or candidate[0] != "{" or candidate[-1] != "}":
        raise MeditationValidationError("Meditation response must be one JSON object")
    try:
        payload = json.loads(candidate)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise MeditationValidationError("Meditation response is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise MeditationValidationError("Meditation JSON must be an object")
    if set(payload) != {"actions"}:
        raise MeditationValidationError("Meditation JSON supports only the actions field")
    actions = payload["actions"]
    if not isinstance(actions, list):
        raise MeditationValidationError("Meditation JSON requires an actions list")
    if len(actions) > max_actions:
        raise MeditationValidationError(
            f"Meditation actions exceeds the limit of {max_actions}"
        )

    normalized: list[Mapping[str, Any]] = []
    for index, raw_action in enumerate(actions):
        if not isinstance(raw_action, dict):
            raise MeditationValidationError(f"actions[{index}] must be an object")
        operation = raw_action.get("operation")
        if operation not in {"create", "update", "delete"}:
            raise MeditationValidationError(f"actions[{index}].operation is unsupported")
        if operation == "create":
            allowed = {"operation", "title", "metadata", "body"}
            required = allowed
        elif operation == "update":
            allowed = {"operation", "habit_id", "title", "metadata", "body"}
            required = {"operation", "habit_id"}
        else:
            allowed = {"operation", "habit_id"}
            required = allowed
        unknown = set(raw_action) - allowed
        missing = required - set(raw_action)
        if unknown:
            raise MeditationValidationError(
                f"actions[{index}] contains unsupported fields: {', '.join(sorted(unknown))}"
            )
        if missing:
            raise MeditationValidationError(
                f"actions[{index}] is missing required fields: {', '.join(sorted(missing))}"
            )

        action: dict[str, Any] = {"operation": operation}
        if operation in {"update", "delete"}:
            habit_id = raw_action.get("habit_id")
            if not isinstance(habit_id, str) or not _HABIT_ID_RE.fullmatch(
                habit_id.strip().casefold()
            ):
                raise MeditationValidationError(
                    f"actions[{index}].habit_id is invalid"
                )
            action["habit_id"] = habit_id.strip().casefold()
        for field, limit, word_limit in (
            ("title", HABIT_TITLE_MAX_CHARS, HABIT_TITLE_MAX_WORDS),
            ("metadata", HABIT_METADATA_MAX_CHARS, HABIT_METADATA_MAX_WORDS),
            ("body", HABIT_BODY_MAX_CHARS, HABIT_BODY_MAX_WORDS),
        ):
            if field in raw_action:
                action[field] = _validated_action_text(
                    raw_action[field],
                    field=f"actions[{index}].{field}",
                    limit=limit,
                    word_limit=word_limit,
                )
        if operation == "update" and not any(
            field in action for field in ("title", "metadata", "body")
        ):
            raise MeditationValidationError(
                f"actions[{index}] update contains no content change"
            )
        normalized.append(action)
    return normalized
