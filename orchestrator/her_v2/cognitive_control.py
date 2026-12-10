"""Provider-neutral cognitive control for tool-enabled HER v2 stages.

The controller stores observable decisions and evidence-linked task progress,
never hidden chain-of-thought. A repeated semantic tool/result cycle is strong
enough to expose one typed decision boundary, unless the cycle is a legitimate
external wait (a render queue still sampling): that case earns one advisory
reminder and a longer observation window owned by the job being polled, so a
slow job is never mistaken for a dead loop.  A structurally unchanged TaskState
is retained only as a low-confidence advisory signal: models can omit or misuse
deltas while doing real work, so that signal alone never withholds ordinary
tools.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import OrderedDict, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from orchestrator.background_jobs import NONTERMINAL_STATES, TERMINAL_STATES

from .task_state import HERTaskState

COGNITIVE_DECISION_TOOL = "hashi_cognitive_decision"
COGNITIVE_CONTROL_VERSION = 4
_CYCLE_REPETITIONS = 3
# A legitimate external wait gets its own longer window, per job: the repeat
# count a dead loop reaches in three samples is not enough evidence that a
# render queue has stalled.  Non-waiting cycles keep the immediate boundary.
_ACTIVE_WAIT_OCCURRENCES = 4
_PROGRESS_STALL_THRESHOLD = 3
_MAX_CYCLE_PERIOD = 12
_MAX_OBSERVATIONS = _CYCLE_REPETITIONS * _MAX_CYCLE_PERIOD * 2

# The user-facing boundary report must name what this stage already verified.
# Cycle detection needs only a short history and clears it when a direction
# change is accepted, so the facts live in their own bounded, curated record
# that survives the revision instead of being recomputed from the history.
_EVIDENCE_LIMIT = 6
_EVIDENCE_DETAIL_CHARS = 60
_EVIDENCE_DETAIL_KEYS = (
    "artifact",
    "output_path",
    "path",
    "job_id",
    "job",
    "url",
    "name",
    "state",
    "status",
    "phase",
    "id",
)

# A tool that reports an external job still making progress (render queues,
# sampling loops) is waiting, not looping.  The first repeat inside such a
# window earns an advisory reminder that keeps the tools available; only a
# repeat past that reminder escalates to the tool-taking decision boundary.
_ACTIVE_WAIT_TOKENS = frozenset(
    {
        "running",
        "queued",
        "sampling",
        "encoding",
        "rendering",
        "pending",
        "processing",
        "in_progress",
        "waiting",
        "downloading",
        "uploading",
    }
)
_ACTIVE_WAIT_KEYS = ("status", "state", "phase", "run_state", "job_status")
_REPORT_ACTIVE_JOB_STATES = _ACTIVE_WAIT_TOKENS | NONTERMINAL_STATES
_REPORT_TERMINAL_JOB_STATES = TERMINAL_STATES | {
    "completed", "done", "canceled", "interrupted", "timed_out",
}
COGNITIVE_CORRECTION_INSTRUCTION = (
    "HASHI_COGNITIVE_CORRECTION: this stage is at a cognitive decision "
    "boundary, and your last message carried no tool call, so it is not the "
    "answer. Submit the structured decision with the "
    + COGNITIVE_DECISION_TOOL
    + " tool (one of its allowed decisions), then carry on."
)
COGNITIVE_FINAL_RESPONSE_INSTRUCTION = (
    "HASHI_FINAL_RESPONSE_REQUIRED: tools are withdrawn for this stage. Reply "
    "in plain language: what was done, which external work is still running if "
    "any, and what happens next. Do not emit tool-call markup."
)

_EVIDENCE_RECEIPT_RE = re.compile(r"(?m)^\s*HASHI_EVIDENCE_RECEIPT:\s*\S+\s*$")
_TASK_STATE_RE = re.compile(r"(?m)^\s*HASHI_TASK_STATE:\s*\{.*\}\s*$")
_HASHI_RECEIPT_RE = re.compile(r"hashi-tool:[^\s\"']+:call:[^\s\"']+:receipt:\d+")
_WAIT_PAIR_RE = re.compile(
    r'"?\b(status|state|phase|run_state|job_status)\b"?\s*[:=]\s*"?([A-Za-z_]+)'
)


def _digest(value: Any) -> str:
    rendered = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return "sha256:" + hashlib.sha256(rendered.encode("utf-8")).hexdigest()


def _normalise_result_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): _normalise_result_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_normalise_result_value(item) for item in value]
    if isinstance(value, str):
        return _normalise_text(value)
    return value


def _wait_token(value: Any) -> str:
    """Return the wait token a status-like value names, if any."""

    if not isinstance(value, str):
        return ""
    token = value.strip().casefold()
    return token if token in _ACTIVE_WAIT_TOKENS else ""


def _active_wait_in_body(output: str) -> str:
    """Return the wait token a result body names, if any."""

    text = _TASK_STATE_RE.sub("", str(output or ""))
    for match in _WAIT_PAIR_RE.finditer(text):
        token = _wait_token(match.group(2))
        if token:
            return token
    return ""


def _reports_active_wait(
    details: Mapping[str, Any] | None,
    output: str = "",
    *,
    is_error: bool = False,
) -> bool:
    """True when a tool result describes an external job still progressing.

    Production tools disagree about where the job status lives: some put it in
    ``details``, some nest it one level down (``details["job"]``), and some only
    write it into the result body (``{"status": "running"}``, ``state: sampling``).
    A wait that is not recognised loses its reminder and takes the hard
    boundary, so every shape a real tool result uses is read here.

    Two results must never count as a wait: a failed call (the job is not
    progressing, the call is), and a result whose own status field is present
    but is not a wait token (its body may quote an older state, e.g. a cached
    ``status: running`` inside an error payload).
    """

    if is_error:
        return False
    declared = False
    if isinstance(details, Mapping):
        if details.get("active_external_wait") is True:
            return True
        for key in _ACTIVE_WAIT_KEYS:
            value = details.get(key)
            if isinstance(value, str) and value.strip():
                declared = True
                if _wait_token(value):
                    return True
        for value in details.values():
            if isinstance(value, Mapping):
                for key in _ACTIVE_WAIT_KEYS:
                    if _wait_token(value.get(key)):
                        return True
    if declared:
        return False
    return bool(_active_wait_in_body(output))


def _normalise_text(value: str) -> str:
    text = _EVIDENCE_RECEIPT_RE.sub("", str(value or ""))
    text = _TASK_STATE_RE.sub("", text)
    text = _HASHI_RECEIPT_RE.sub("<evidence-receipt>", text)
    return " ".join(text.split())


def canonical_tool_arguments(arguments: Mapping[str, Any] | None) -> Any:
    """Return exact semantic arguments in stable mapping order.

    Request IDs and time ranges can identify the user's real target, so their
    values are intentionally retained. Request-local TaskState metadata is
    removed by the registry before this function is called.
    """

    return {
        str(key): value
        for key, value in sorted(
            dict(arguments or {}).items(), key=lambda pair: str(pair[0])
        )
    }


def canonical_tool_result(output: str, details: Mapping[str, Any] | None) -> Any:
    """Return the semantic result while ignoring receipts and state projection."""

    text = _EVIDENCE_RECEIPT_RE.sub("", str(output or "")).strip()
    text = _TASK_STATE_RE.sub("", text).strip()
    parsed: Any = None
    if text[:1] in {"{", "["}:
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
    if parsed is None:
        parsed = _normalise_text(text)
    elif isinstance(parsed, Mapping) and {
        "status",
        "effect",
        "data",
    }.issubset(parsed):
        # Smart Tool warnings are advisory and may first appear at the repeat
        # threshold. They must not make otherwise identical evidence look new.
        parsed = {key: value for key, value in parsed.items() if key != "warning"}
    semantic_details = {
        key: value
        for key, value in dict(details or {}).items()
        if str(key).strip().casefold()
        in {
            "blocked",
            "control_disposition",
            "is_error",
            "smart_effect",
            "smart_status",
            "state_changed",
            "unavailable",
        }
    }
    return _normalise_result_value({"output": parsed, "details": semantic_details})


def _state_changed(output: str, details: Mapping[str, Any] | None) -> bool | None:
    metadata = dict(details or {})
    for key in ("state_changed", "changed"):
        if metadata.get(key) is True:
            return True
        if metadata.get(key) is False:
            return False
    effect = str(metadata.get("smart_effect") or "").strip().casefold()
    if effect == "changed":
        return True
    if effect in {"no_change", "observed"}:
        return False
    text = _TASK_STATE_RE.sub("", _EVIDENCE_RECEIPT_RE.sub("", str(output or "")))
    text = text.strip()
    if text[:1] == "{":
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, Mapping):
            parsed_effect = str(parsed.get("effect") or "").strip().casefold()
            if parsed_effect == "changed":
                return True
            if parsed_effect in {"no_change", "observed"}:
                return False
            data = parsed.get("data")
            if isinstance(data, Mapping):
                for key in ("state_changed", "changed"):
                    if data.get(key) is True:
                        return True
                    if data.get(key) is False:
                        return False
    return None


def _evidence_detail(details: Mapping[str, Any] | None, output: str) -> str:
    """One short, already-verified fact worth carrying into the report.

    Prefers a named artifact/locator from the tool's own details and falls back
    to the first non-empty line of its output.  Truncated on purpose: the report
    must stay a summary, never the full tool output.
    """

    if isinstance(details, Mapping):
        for key in _EVIDENCE_DETAIL_KEYS:
            value = details.get(key)
            if isinstance(value, (str, int, float, bool)) and str(value).strip():
                return " ".join(str(value).split())[:_EVIDENCE_DETAIL_CHARS]
    for line in str(output or "").splitlines():
        text = " ".join(line.split())
        if text:
            return text[:_EVIDENCE_DETAIL_CHARS]
    return ""


@dataclass(frozen=True)
class ToolObservation:
    tool_name: str
    tool_profile: str
    action_fingerprint: str
    result_fingerprint: str
    state_changed: bool | None
    is_error: bool
    progress_signature: str = ""
    active_wait: bool = False

    @property
    def semantic_fingerprint(self) -> str:
        return _digest(
            [
                self.tool_name,
                self.action_fingerprint,
                self.result_fingerprint,
                self.is_error,
            ]
        )


@dataclass(frozen=True)
class CognitiveInterrupt:
    code: str
    stage: str
    cycle_period: int
    cycle_repetitions: int
    cycle_tools: tuple[str, ...]
    cycle_signature: str
    repeated_after_intervention: bool
    observation_count: int
    detection_kind: str = "semantic_cycle"
    progress_signature: str = ""
    stall_count: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "stage": self.stage,
            "cycle_period": self.cycle_period,
            "cycle_repetitions": self.cycle_repetitions,
            "cycle_tools": list(self.cycle_tools),
            "cycle_signature": self.cycle_signature,
            "repeated_after_intervention": self.repeated_after_intervention,
            "observation_count": self.observation_count,
            "detection_kind": self.detection_kind,
            "progress_signature": self.progress_signature or None,
            "stall_count": self.stall_count,
            "new_evidence": False,
            "state_changed": False,
        }


class StageCognitiveController:
    """Track one stage's observable decisions, cycles, and task progress."""

    def __init__(
        self,
        *,
        stage: str,
        goal: str,
        task_state: HERTaskState | None = None,
    ) -> None:
        self.stage = str(stage or "tool").strip().casefold() or "tool"
        self.goal_sha256 = _digest(str(goal or ""))
        self.task_state = task_state
        self._history: deque[ToolObservation] = deque(maxlen=_MAX_OBSERVATIONS)
        # Kept across direction changes: the report may cite what already ran.
        self._evidence: deque[tuple[str, str, str, str]] = deque(
            maxlen=_EVIDENCE_LIMIT
        )
        self._watched_jobs: OrderedDict[str, None] = OrderedDict()
        self._seen_cycle_signatures: set[str] = set()
        self._correction_sent = False
        self._reminded_waits: set[str] = set()
        self._wait_windows: dict[str, int] = {}
        self._pending_soft_reminder = ""
        self._interrupt: CognitiveInterrupt | None = None
        self._mode = "observing"
        self._active_tool_allowlist: frozenset[str] | None = None
        self._accepted_directions: set[str] = set()
        self._focus_target = ""
        self._revised_direction = ""
        self._expected_change = ""
        self._stop_condition = ""
        self._progress_stall_count = 0
        self._stagnation_signal_count = 0
        self._last_stagnation_signal_signature = ""
        self._last_progress_signature = (
            task_state.progress_signature() if task_state is not None else ""
        )
        self._intervention_progress_signature = ""
        self._recovery_epoch = 0
        self._interrupt_count = 0
        self._decision_count = 0
        self._last_decision = ""

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def active_tool_allowlist(self) -> frozenset[str] | None:
        return self._active_tool_allowlist

    @property
    def interrupt(self) -> CognitiveInterrupt | None:
        return self._interrupt

    @property
    def awaiting_decision(self) -> bool:
        return self._mode in {"decision_required", "terminal_decision_required"}

    @property
    def final_response_required(self) -> bool:
        return self._mode == "final_response_required"

    def observe(
        self,
        *,
        tool_name: str,
        arguments: Mapping[str, Any] | None,
        output: str,
        details: Mapping[str, Any] | None,
        is_error: bool,
        tool_profile: str = "generic",
        progress_signature: str = "",
        progress_tracking_armed: bool = False,
        progress_boundary: bool = True,
    ) -> CognitiveInterrupt | None:
        if self._mode != "observing":
            return None
        result = canonical_tool_result(output, details)
        observation = ToolObservation(
            tool_name=str(tool_name or "unknown").strip() or "unknown",
            tool_profile=(
                str(tool_profile or "generic").strip().casefold() or "generic"
            ),
            action_fingerprint=_digest(canonical_tool_arguments(arguments)),
            result_fingerprint=_digest(result),
            state_changed=_state_changed(output, details),
            is_error=bool(is_error),
            progress_signature=str(progress_signature or ""),
            active_wait=_reports_active_wait(
                details, output, is_error=bool(is_error)
            ),
        )
        self._history.append(observation)
        if not self._record_background_job_report(
            observation, arguments or {}, result["output"],
        ):
            state = (
                "error" if observation.is_error
                else ("waiting" if observation.active_wait else "ok")
            )
            evidence = (
                observation.tool_name, observation.tool_profile, state,
                _evidence_detail(details, output),
            )
            if evidence in self._evidence:
                self._evidence.remove(evidence)
            self._evidence.append(evidence)
        detected = self._detect_cycle()
        if detected is not None:
            period, block = detected
            signature = self._cycle_signature(block)
            repeated = bool(
                signature in self._seen_cycle_signatures and self._recovery_epoch
            )
            self._seen_cycle_signatures.add(signature)
            if self._active_wait_window(block):
                return None
            return self._raise_interrupt(
                code=(
                    "NO_MEANINGFUL_PROGRESS" if repeated else "NO_NEW_INFORMATION_CYCLE"
                ),
                detection_kind="semantic_cycle",
                cycle_period=period,
                cycle_tools=tuple(item.tool_name for item in block),
                cycle_signature=signature,
                repeated_after_intervention=repeated,
                progress_signature=observation.progress_signature,
                stall_count=0,
            )
        self._observe_progress(
            observation,
            armed=bool(progress_tracking_armed),
            boundary=bool(progress_boundary),
        )
        return None

    def _record_background_job_report(
        self,
        observation: ToolObservation,
        arguments: Mapping[str, Any],
        output: Any,
    ) -> bool:
        """Keep job records and command logs out of the generic evidence list."""

        name = observation.tool_name
        if name == "background_job_tail":
            return True
        if name not in {"background_job_status", "background_job_list"}:
            return False
        if observation.is_error:
            return True

        if isinstance(output, Mapping) and {"status", "effect", "data"} <= output.keys():
            if output["status"] != "success":
                return True
            output = output["data"]

        requested_id = str(arguments.get("job_id") or "").strip()
        if name == "background_job_status" and requested_id:
            if isinstance(output, Mapping) and output.get("job_id") == requested_id:
                self._update_watched_job(output)
        elif isinstance(output, list):
            # Listings can be limited or filtered. Only update the jobs present.
            for record in reversed(output):
                if isinstance(record, Mapping):
                    self._update_watched_job(record)
        return True

    def _update_watched_job(self, record: Mapping[str, Any]) -> None:
        job_id = record.get("job_id")
        state = record.get("state")
        if not isinstance(job_id, str) or not job_id.strip() or not isinstance(state, str):
            return

        state = state.strip().casefold()
        if state in _REPORT_TERMINAL_JOB_STATES:
            self._watched_jobs.pop(job_id, None)
        elif state in _REPORT_ACTIVE_JOB_STATES:
            self._watched_jobs[job_id] = None
            self._watched_jobs.move_to_end(job_id)
            if len(self._watched_jobs) > _MAX_OBSERVATIONS:
                self._watched_jobs.popitem(last=False)

    def _raise_interrupt(
        self,
        *,
        code: str,
        detection_kind: str,
        cycle_period: int,
        cycle_tools: tuple[str, ...],
        cycle_signature: str,
        repeated_after_intervention: bool,
        progress_signature: str,
        stall_count: int,
    ) -> CognitiveInterrupt:
        self._interrupt_count += 1
        interrupt = CognitiveInterrupt(
            code=code,
            stage=self.stage,
            cycle_period=cycle_period,
            cycle_repetitions=(
                _CYCLE_REPETITIONS
                if detection_kind == "semantic_cycle"
                else _PROGRESS_STALL_THRESHOLD
            ),
            cycle_tools=cycle_tools,
            cycle_signature=cycle_signature,
            repeated_after_intervention=repeated_after_intervention,
            observation_count=len(self._history),
            detection_kind=detection_kind,
            progress_signature=progress_signature,
            stall_count=stall_count,
        )
        self._interrupt = interrupt
        self._mode = (
            "terminal_decision_required"
            if repeated_after_intervention
            else "decision_required"
        )
        return interrupt

    def _observe_progress(
        self,
        observation: ToolObservation,
        *,
        armed: bool,
        boundary: bool,
    ) -> None:
        signature = observation.progress_signature
        if not armed or not signature:
            self._progress_stall_count = 0
            self._last_stagnation_signal_signature = ""
            if signature:
                self._last_progress_signature = signature
            return
        # Parallel calls from one provider response deliberately carry the same
        # delta ID. They are one cognitive boundary, not several stalled turns.
        if not boundary:
            return
        if (
            observation.tool_profile
            in {
                "poll",
                "verify",
                "idempotent_action",
                "side_effect_action",
            }
            and not observation.is_error
        ) or observation.state_changed is True:
            self._progress_stall_count = 0
            self._last_stagnation_signal_signature = ""
            self._last_progress_signature = signature
            return
        if self._last_progress_signature and signature != self._last_progress_signature:
            self._progress_stall_count = 0
            self._last_stagnation_signal_signature = ""
            self._last_progress_signature = signature
            # Evidence-bound progress proves the previous direction recovered.
            self._recovery_epoch = 0
            self._intervention_progress_signature = ""
            return
        self._last_progress_signature = signature
        self._progress_stall_count += 1
        if self._progress_stall_count < _PROGRESS_STALL_THRESHOLD:
            return
        # Missing/no-op model deltas are not proof that execution itself is
        # stalled.  Saturate one advisory signal and keep the tools available;
        # the independent semantic-cycle detector remains the hard safety net.
        if signature != self._last_stagnation_signal_signature:
            self._stagnation_signal_count += 1
            self._last_stagnation_signal_signature = signature
        self._progress_stall_count = _PROGRESS_STALL_THRESHOLD

    def _detect_cycle(self) -> tuple[int, tuple[ToolObservation, ...]] | None:
        history = tuple(self._history)
        maximum = min(_MAX_CYCLE_PERIOD, len(history) // _CYCLE_REPETITIONS)
        for period in range(1, maximum + 1):
            required = period * _CYCLE_REPETITIONS
            suffix = history[-required:]
            blocks = tuple(
                suffix[index * period : (index + 1) * period]
                for index in range(_CYCLE_REPETITIONS)
            )
            semantic_blocks = tuple(
                tuple(item.semantic_fingerprint for item in block) for block in blocks
            )
            if any(block != semantic_blocks[0] for block in semantic_blocks[1:]):
                continue
            if any(item.state_changed is True for item in suffix):
                continue
            progress = {
                item.progress_signature for item in suffix if item.progress_signature
            }
            if len(progress) > 1:
                continue
            return period, tuple(blocks[-1])
        return None

    @staticmethod
    def _cycle_signature(block: Sequence[ToolObservation]) -> str:
        tokens = tuple(item.semantic_fingerprint for item in block)
        rotations = tuple(
            tokens[index:] + tokens[:index] for index in range(len(tokens))
        )
        return _digest(min(rotations))

    def interrupt_payload(self) -> dict[str, Any]:
        if self._interrupt is None:
            return {}
        terminal = self._interrupt.repeated_after_intervention
        decisions = (
            ["FINALIZE", "BLOCKED"]
            if terminal
            else ["FINALIZE", "REVISE_DIRECTION", "BLOCKED"]
        )
        return {
            "type": "HASHI_COGNITIVE_INTERRUPT",
            "version": COGNITIVE_CONTROL_VERSION,
            "interrupt": self._interrupt.as_dict(),
            "cognitive_state": {
                "goal_sha256": self.goal_sha256,
                "focus_target": self._focus_target or None,
                "revised_direction": self._revised_direction or None,
                "expected_change": self._expected_change or None,
                "stop_condition": self._stop_condition or None,
                # Compatibility aliases for v1 audit readers.
                "current_hypothesis": self._revised_direction or None,
                "unresolved_question": self._focus_target or None,
                "expected_distinct_evidence": self._expected_change or None,
                "task_state": (
                    self.task_state.prompt_snapshot()
                    if self.task_state is not None
                    else None
                ),
                "tools_withheld": True,
            },
            "required_next_action": {
                "tool": COGNITIVE_DECISION_TOOL,
                "allowed_decisions": decisions,
                "instruction": (
                    "Do not continue the stalled direction. Call the only "
                    "available cognitive decision tool. This requests a typed "
                    "decision conclusion, not hidden chain-of-thought."
                ),
            },
        }

    def decision_schema(self) -> dict[str, Any]:
        allowed = (
            ["FINALIZE", "BLOCKED"]
            if self._mode == "terminal_decision_required"
            else ["FINALIZE", "REVISE_DIRECTION", "BLOCKED"]
        )
        return {
            "type": "function",
            "function": {
                "name": COGNITIVE_DECISION_TOOL,
                "description": (
                    "Resolve a HASHI no-progress interrupt. This records a "
                    "direction decision only; never include hidden reasoning."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "decision": {"type": "string", "enum": allowed},
                        "new_focus": {"type": "string"},
                        "revised_direction": {"type": "string"},
                        "expected_change": {"type": "string"},
                        "stop_condition": {"type": "string"},
                        "requested_tools": {
                            "type": "array",
                            "items": {"type": "string"},
                            "uniqueItems": True,
                        },
                        "summary": {"type": "string"},
                        # Accepted only as an in-flight v1 compatibility shape.
                        "hypothesis": {"type": "string"},
                        "unresolved_question": {"type": "string"},
                        "expected_distinct_evidence": {"type": "string"},
                    },
                    "required": ["decision"],
                    "additionalProperties": False,
                },
            },
        }

    def decide(
        self,
        arguments: Mapping[str, Any] | None,
        *,
        available_tools: Sequence[str],
    ) -> tuple[dict[str, Any], bool]:
        if not self.awaiting_decision:
            return (
                {"status": "rejected", "code": "NO_COGNITIVE_DECISION_REQUIRED"},
                True,
            )
        payload = dict(arguments or {})
        decision = str(payload.get("decision") or "").strip().upper()
        legacy_revision = decision == "NEW_HYPOTHESIS"
        if legacy_revision and self._mode != "terminal_decision_required":
            decision = "REVISE_DIRECTION"
            payload.setdefault("new_focus", payload.get("unresolved_question"))
            payload.setdefault("revised_direction", payload.get("hypothesis"))
            payload.setdefault(
                "expected_change", payload.get("expected_distinct_evidence")
            )
        allowed_decisions = (
            {"FINALIZE", "BLOCKED"}
            if self._mode == "terminal_decision_required"
            else {"FINALIZE", "REVISE_DIRECTION", "BLOCKED"}
        )
        if decision not in allowed_decisions:
            return (
                {
                    "status": "rejected",
                    "code": "INVALID_COGNITIVE_DECISION",
                    "allowed_decisions": sorted(allowed_decisions),
                },
                True,
            )

        if decision == "REVISE_DIRECTION":
            required = {
                key: str(payload.get(key) or "").strip()
                for key in (
                    "new_focus",
                    "revised_direction",
                    "expected_change",
                    "stop_condition",
                )
            }
            missing = sorted(key for key, value in required.items() if not value)
            requested = tuple(
                dict.fromkeys(
                    str(item or "").strip()
                    for item in (payload.get("requested_tools") or [])
                    if str(item or "").strip()
                )
            )
            available = {str(item) for item in available_tools}
            unknown = sorted(set(requested).difference(available))
            if missing or not requested or unknown:
                return (
                    {
                        "status": "rejected",
                        "code": "INCOMPLETE_REVISED_DIRECTION",
                        "missing": missing + ([] if requested else ["requested_tools"]),
                        "unknown_tools": unknown,
                    },
                    True,
                )
            direction_key = _digest(
                [
                    _normalise_text(required["new_focus"]),
                    _normalise_text(required["expected_change"]),
                    sorted(requested),
                ]
            )
            if direction_key in self._accepted_directions:
                return (
                    {
                        "status": "rejected",
                        "code": "DIRECTION_NOT_STRUCTURALLY_DISTINCT",
                    },
                    True,
                )
            self._accepted_directions.add(direction_key)
            self._focus_target = required["new_focus"]
            self._revised_direction = required["revised_direction"]
            self._expected_change = required["expected_change"]
            self._stop_condition = required["stop_condition"]
            self._active_tool_allowlist = frozenset(requested)
            if self.task_state is not None:
                self.task_state.revise_direction(
                    target_id=self._focus_target,
                    direction=self._revised_direction,
                    expected_change=self._expected_change,
                    stop_condition=self._stop_condition,
                    source=f"cognitive:{self.stage}",
                )
                self._intervention_progress_signature = (
                    self.task_state.progress_signature()
                )
            else:
                self._intervention_progress_signature = self._last_progress_signature
            self._recovery_epoch += 1
            self._progress_stall_count = 0
            self._history.clear()
            self._mode = "observing"
            self._interrupt = None
            instruction = (
                "The structurally distinct direction was recorded and only the "
                "requested tools are reopened. Seek the stated evidence change. "
                "If the stop condition is reached, return the normal stage response."
            )
        else:
            self._active_tool_allowlist = frozenset()
            self._mode = "final_response_required"
            instruction = (
                "Return the normal required response for this stage now. "
                "Represent completed evidence and limitations truthfully; do not "
                "call another tool."
            )

        self._decision_count += 1
        self._last_decision = decision
        return (
            {
                "status": "accepted",
                "type": "HASHI_COGNITIVE_DECISION",
                "version": COGNITIVE_CONTROL_VERSION,
                "decision": decision,
                "stage": self.stage,
                "legacy_alias_used": legacy_revision,
                "tools_reopened": (
                    sorted(self._active_tool_allowlist)
                    if decision == "REVISE_DIRECTION"
                    else []
                ),
                "instruction": instruction,
            },
            False,
        )

    def note_provider_completion(self) -> str:
        """Record a tool-free response at the cognitive boundary.

        A tool-free reply is never the answer while the stage still owes a
        structured decision: the first one earns exactly one corrective replay,
        and a second one withdraws the tools so the model explains in prose
        instead of leaking unstructured tool-call markup to the user.
        """

        if self.awaiting_decision:
            if not self._correction_sent:
                self._correction_sent = True
                return "CORRECTION_REQUIRED"
            self._decision_count += 1
            self._last_decision = "FINAL_RESPONSE_REQUIRED"
            self._mode = "final_response_required"
            return "FINAL_RESPONSE_REQUIRED"
        if self.final_response_required:
            self._mode = "completed"
            return self._last_decision or "FINALIZE"
        if self._mode == "observing":
            self._mode = "completed"
        return ""

    def _active_wait_window(self, block: Sequence[ToolObservation]) -> bool:
        """Give a legitimate external wait its own longer observation window.

        The window belongs to the job being polled, not to the stage: one job
        that keeps sampling, and a different job later in the same stage, each
        earn the extra repeats.  The first repeat of a job stages one advisory
        reminder; the hard boundary only lands once the same job has repeated
        _ACTIVE_WAIT_OCCURRENCES times.  A cycle that is not an external wait
        still reaches the boundary on its first repeat.
        """

        if not block or not all(item.active_wait for item in block):
            return False
        key = self._wait_job_key(block)
        seen = self._wait_windows.get(key, 0) + 1
        self._wait_windows[key] = seen
        if seen >= _ACTIVE_WAIT_OCCURRENCES:
            return False
        if key not in self._reminded_waits:
            self._reminded_waits.add(key)
            tools = ", ".join(sorted({item.tool_name for item in block}))
            self._pending_soft_reminder = (
                "HASHI_COGNITIVE_REMINDER: "
                + tools
                + " keeps reporting an external job that is still making progress, "
                "so this is a legitimate wait rather than a dead loop. Tools stay "
                "available: widen the polling interval, report the progress to the "
                "user and wait in the background, or submit a structured decision "
                "with " + COGNITIVE_DECISION_TOOL + " if the job is really stuck."
            )
        return True

    @staticmethod
    def _wait_job_key(block: Sequence[ToolObservation]) -> str:
        """Identity of the external job a wait block polls."""

        last = block[-1]
        return f"{last.tool_name}:{last.action_fingerprint}"

    def take_soft_reminder(self) -> str:
        """Return and clear the pending advisory reminder, if any."""

        reminder = self._pending_soft_reminder
        self._pending_soft_reminder = ""
        return reminder

    def correction_instruction(self) -> str:
        """Instruction for the single corrective replay at the boundary."""

        return COGNITIVE_CORRECTION_INSTRUCTION

    def final_response_instruction(self) -> str:
        """Instruction for the tool-free plain-language report."""

        return COGNITIVE_FINAL_RESPONSE_INSTRUCTION

    def final_response_message(self) -> str:
        """Plain-language report the stage returns instead of raw model text."""

        lines = [
            "I paused the tool loop for this step instead of repeating it.",
        ]
        if self._interrupt is not None:
            tools = ", ".join(self._interrupt.cycle_tools)
            if tools:
                lines.append("Repeated tool: " + tools + ".")
            lines.append(
                "Reason: "
                + self._interrupt.code.replace("_", " ").lower()
                + "."
            )
        lines.append(
            "The assistant did not submit the structured decision this stage "
            "required, so the step stopped here rather than showing you raw "
            "tool-call text."
        )
        lines.append(
            "Tell me how to continue (resume, change direction, or stop) and I "
            "will carry on from the last recorded step."
        )
        return "\n".join(lines)

    def report_brief(self) -> str:
        """Facts this stage already established, for the tool-free report.

        The boundary report is a fresh call: without this it only sees the
        original stage prompt and cannot say what finished, what is still
        running, or why the stage paused.
        """

        lines = [
            f"- stage: {self.stage}",
            f"- mode: {self.mode}",
            f"- decision: {self._last_decision or 'none yet'}",
            f"- tool calls since the last direction change: {len(self._history)}",
        ]
        for label, value in (
            ("revised direction", getattr(self, "_revised_direction", "")),
            ("expected change", getattr(self, "_expected_change", "")),
            ("stop condition", getattr(self, "_stop_condition", "")),
        ):
            text = str(value or "").strip()
            if text:
                lines.append(f"- {label}: {text[:200]}")
        if self._watched_jobs:
            lines.append(
                "- jobs still being watched: "
                + ", ".join(sorted(tuple(self._watched_jobs)[-4:]))
            )
        if self._evidence:
            lines.append(
                "- verified results so far (kept across direction changes):"
            )
            for name, profile, state, detail in self._evidence:
                line = f"  - {name} ({profile}): {state}"
                if detail:
                    line += f" - {detail}"
                lines.append(line)
        return "\n".join(lines)

    def snapshot(self) -> dict[str, Any]:
        return {
            "version": COGNITIVE_CONTROL_VERSION,
            "stage": self.stage,
            "goal_sha256": self.goal_sha256,
            "mode": self._mode,
            "observation_count": len(self._history),
            "interrupt_count": self._interrupt_count,
            "decision_count": self._decision_count,
            "last_decision": self._last_decision or None,
            "progress_stall_count": self._progress_stall_count,
            "stagnation_signal_count": self._stagnation_signal_count,
            "correction_sent": self._correction_sent,
            "stagnation_enforcement": "advisory_only",
            "last_progress_signature": self._last_progress_signature or None,
            "recovery_epoch": self._recovery_epoch,
            "active_tool_allowlist": (
                sorted(self._active_tool_allowlist)
                if self._active_tool_allowlist is not None
                else None
            ),
            "focus_target": self._focus_target or None,
            "revised_direction": self._revised_direction or None,
            "expected_change": self._expected_change or None,
            "stop_condition": self._stop_condition or None,
            # Compatibility aliases for consumers of the v1 audit payload.
            "current_hypothesis": self._revised_direction or None,
            "unresolved_question": self._focus_target or None,
            "expected_distinct_evidence": self._expected_change or None,
            "task_state": (
                self.task_state.prompt_snapshot()
                if self.task_state is not None
                else None
            ),
            "interrupt": self._interrupt.as_dict() if self._interrupt else None,
        }


def cognitive_system_contract() -> str:
    """Return the mandatory contract installed for every HER v2 tool stage."""

    return """## HASHI tool-boundary cognitive control

Treat every tool result as evidence, not as permission to keep acting. At each
tool boundary, decide whether the result changed relevant state, answered the
current question, falsified the current direction, or satisfied the stage's
completion criteria. Do not repeat actions that cannot change the task model.

HASHI treats a structurally unchanged TaskState as an advisory signal because
missing model-authored deltas do not prove that real work stopped. That signal
alone never withholds tools. HASHI may temporarily replace the ordinary tools
with `hashi_cognitive_decision` only after detecting a repeated semantic
tool/result sequence. When that happens, do not continue the old direction.
Record exactly one typed decision: FINALIZE, REVISE_DIRECTION, or BLOCKED.
REVISE_DIRECTION must name a
new focus, the changed direction, the evidence change that would make it useful,
an explicit stop condition, and only the tools required to test it. This is a
decision-state contract; never expose hidden chain-of-thought. After FINALIZE or
BLOCKED, return the normal response required by the current stage."""


__all__ = [
    "COGNITIVE_CONTROL_VERSION",
    "COGNITIVE_DECISION_TOOL",
    "CognitiveInterrupt",
    "StageCognitiveController",
    "ToolObservation",
    "canonical_tool_arguments",
    "canonical_tool_result",
    "cognitive_system_contract",
]
