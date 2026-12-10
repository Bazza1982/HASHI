import inspect
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from adapters.base import BackendResponse
from adapters.hashi_api import HashiApiAdapter
from adapters.her_v2_provider import (
    HashiStageProvider,
    _CognitiveControlToolRegistry,
    _DelegatedToolRegistry,
)
from adapters.openrouter_api import _APIResult
from orchestrator.her_v2.cognitive_control import (
    COGNITIVE_DECISION_TOOL,
    StageCognitiveController,
    canonical_tool_arguments,
    canonical_tool_result,
)
from orchestrator.her_v2.config import ProviderProfile
from orchestrator.her_v2.models import Effort, Stage, StageRequest
from orchestrator.her_v2.task_state import (
    HASHI_TASK_DELTA_ARGUMENT,
    HERTaskState,
    task_state_contract,
)
from tools.registry import ToolResult

_TOOLS = ("probe_a", "probe_b", "probe_c", "probe_d", "probe_e")


def test_task_state_contract_distinguishes_sequential_and_parallel_delta_ids():
    prompt = task_state_contract(
        HERTaskState(goal="Keep making evidence progress").prompt_snapshot(),
        stage="execution",
        tool_enabled=True,
    )

    assert "new unique `delta_id` for each sequential assistant" in prompt
    assert "parallel tool calls emitted together" in prompt
    assert "same assistant response should share one ID" in prompt


def test_task_state_retains_long_text_and_all_evidence_backed_facts():
    goal = "G" * 2_000
    state = HERTaskState(goal=goal)

    for index in range(80):
        evidence = f"receipt-{index}"
        claim = f"fact-{index}:" + ("x" * 900)
        state.observe_evidence([evidence])
        applied = state.apply_delta(
            {
                "delta_id": f"delta-{index}",
                "add_facts": [
                    {
                        "id": f"fact-{index}",
                        "claim": claim,
                        "evidence_refs": [evidence],
                    }
                ],
            },
            source="execution",
        )
        assert applied.status == "accepted"

    snapshot = state.snapshot()
    assert snapshot["goal"] == goal
    assert len(snapshot["facts"]) == 80
    assert snapshot["facts"][0]["id"] == "fact-0"
    assert len(snapshot["facts"][0]["claim"]) > 900
    assert snapshot["recent_available_evidence_refs"] == [
        f"receipt-{index}" for index in range(80)
    ]
    assert "truncated_counts" not in snapshot


def _request(stage: Stage, *, task_state=None) -> StageRequest:
    return StageRequest(
        turn_id="turn-cognitive-1",
        request_ref="request-cognitive-1",
        stage=stage,
        role=stage.value,
        attempt=1,
        goal="Finish the task without repeating unchanged inspections.",
        classification=None,
        effort=Effort.MEDIUM,
        allow_tools=True,
        allow_side_effects=True,
        invocation_id=f"turn-cognitive-1:{stage.value}:1",
        task_state=task_state,
    )


class _Registry:
    max_loops = None

    def __init__(self, names=_TOOLS):
        self.names = tuple(names)
        self.calls = []

    def get_tool_definitions(self, tiers=None):
        del tiers
        return [
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": f"Run {name}.",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
            for name in self.names
        ]

    def is_allowed(self, name):
        return name in self.names

    def is_read_only(self, name):
        return name in self.names

    async def execute(self, name, arguments, tool_call_id=""):
        self.calls.append((name, arguments, tool_call_id))
        serial = len(self.calls)
        return ToolResult(
            tool_call_id=tool_call_id,
            output=(
                json.dumps(
                    {
                        "status": "success",
                        "effect": "observed",
                        "data": {"tool": name, "value": "unchanged"},
                        "warning": (
                            {"code": "same_result_repeated"}
                            if serial > len(self.names)
                            else None
                        ),
                    },
                    sort_keys=True,
                )
                + "\n\nHASHI_EVIDENCE_RECEIPT: "
                + f"hashi-tool:turn:planning:call:call-{serial}:receipt:{serial}"
            ),
            details={
                "smart_effect": "observed",
                "receipt_serial": serial,
                "evidence_ref": f"receipt-{serial}",
            },
        )


class _RunQuestionRegistry(_Registry):
    def __init__(self, terminal_state="consumed"):
        super().__init__(("ask_user", "get_user_answer"))
        self.answer_polls = 0
        self.terminal_state = terminal_state
        from datetime import datetime, timedelta, timezone
        self.expires_at = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()

    async def execute(self, name, arguments, tool_call_id=""):
        self.calls.append((name, arguments, tool_call_id))
        if name == "ask_user":
            state = "pending"
            answer = None
        else:
            self.answer_polls += 1
            state = "pending" if self.answer_polls == 1 else self.terminal_state
            answer = (
                None
                if state != "consumed"
                else {
                    "option_id": "follow",
                    "text": "",
                    "author": "authenticated_user",
                    "grants_permissions": False,
                }
            )
        return ToolResult(
            tool_call_id=tool_call_id,
            output=json.dumps(
                {
                    "ok": True,
                    "question": {
                        "question_id": "que-1",
                        "state": state,
                        "answer": answer,
                        "expires_at": self.expires_at,
                    },
                }
            )
            + "\n\nHASHI_EVIDENCE_RECEIPT: question-receipt",
        )


def _tool_names(definitions):
    return [item["function"]["name"] for item in definitions]


@pytest.mark.asyncio
async def test_pending_run_question_blocks_terminal_response_until_answer_consumed():
    base = _RunQuestionRegistry()
    registry = _CognitiveControlToolRegistry(base, _request(Stage.EXECUTION))

    created = await registry.execute(
        "ask_user",
        {
            "question": "Which option?",
            "options": [{"id": "follow", "label": "Follow"}],
        },
        "ask-1",
    )
    assert '"state": "pending"' in created.output

    resolution = await registry.wait_before_terminal_response()

    assert resolution == {
        "type": "hashi.run_question.resolution",
        "questions": [
            {
                "question_id": "que-1",
                "state": "consumed",
                "answer": {
                    "option_id": "follow",
                    "text": "",
                    "author": "authenticated_user",
                    "grants_permissions": False,
                },
                "expires_at": base.expires_at,
            }
        ],
    }
    assert [call[0] for call in base.calls] == [
        "ask_user",
        "get_user_answer",
        "get_user_answer",
    ]
    assert base.calls[1][1]["wait_seconds"] == 0
    assert 0 < base.calls[2][1]["wait_seconds"] <= 30
    assert await registry.wait_before_terminal_response() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_state", ["expired", "cancelled"])
async def test_closed_run_question_releases_guard_without_inventing_answer(
    terminal_state,
):
    base = _RunQuestionRegistry(terminal_state=terminal_state)
    registry = _CognitiveControlToolRegistry(base, _request(Stage.EXECUTION))
    await registry.execute(
        "ask_user",
        {"question": "Still needed?", "allow_free_text": True},
        "ask-closed",
    )

    resolution = await registry.wait_before_terminal_response()

    assert resolution["questions"] == [
        {
            "question_id": "que-1",
            "state": terminal_state,
            "answer": None,
            "expires_at": base.expires_at,
        }
    ]


def test_semantic_result_ignores_receipts_timestamps_and_repeat_warning():
    first = canonical_tool_result(
        json.dumps(
            {
                "status": "success",
                "effect": "observed",
                "data": {"value": 7},
                "warning": None,
            }
        )
        + "\nHASHI_EVIDENCE_RECEIPT: hashi-tool:a:b:call:c:receipt:1",
        {
            "receipt_serial": 1,
            "evidence_ref": "one",
            "timestamp": "2026-09-01T00:00:00Z",
            "duration_ms": 10,
            "smart_effect": "observed",
        },
    )
    second = canonical_tool_result(
        json.dumps(
            {
                "status": "success",
                "effect": "observed",
                "data": {"value": 7},
                "warning": {"code": "same_result_repeated"},
            }
        )
        + "\nHASHI_EVIDENCE_RECEIPT: hashi-tool:a:b:call:d:receipt:2"
        + '\nHASHI_TASK_STATE: {"version":2,"focus":"different"}',
        {
            "receipt_serial": 2,
            "evidence_ref": "two",
            "timestamp": "2026-09-01T00:00:05Z",
            "duration_ms": 30,
            "smart_effect": "observed",
        },
    )

    assert first == second


def test_semantic_arguments_preserve_target_ids_and_time_ranges():
    first = canonical_tool_arguments(
        {"request_id": "request-a", "since": "2026-09-01T00:00:00Z"}
    )
    second = canonical_tool_arguments(
        {"request_id": "request-b", "since": "2026-09-01T00:05:00Z"}
    )

    assert first != second


@pytest.mark.parametrize(
    "stage",
    [
        Stage.DIRECT,
        Stage.EXECUTION,
    ],
)
def test_a_b_c_d_e_cycle_is_detected_in_every_tool_stage(stage):
    controller = StageCognitiveController(stage=stage.value, goal="same goal")
    interrupt = None

    for cycle in range(3):
        for index, tool_name in enumerate(_TOOLS):
            interrupt = controller.observe(
                tool_name=tool_name,
                arguments={"path": f"artifact-{index}"},
                output=json.dumps(
                    {
                        "status": "success",
                        "effect": "observed",
                        "data": {"value": index},
                        "warning": (
                            {"code": "same_result_repeated"} if cycle else None
                        ),
                    }
                )
                + "\nHASHI_EVIDENCE_RECEIPT: "
                + f"hashi-tool:turn:{stage.value}:call:{cycle}-{index}:receipt:{cycle * 5 + index}",
                details={
                    "smart_effect": "observed",
                    "receipt_serial": cycle * 5 + index,
                },
                is_error=False,
            )
            if cycle < 2 or index < 4:
                assert interrupt is None

    assert interrupt is not None
    assert interrupt.code == "NO_NEW_INFORMATION_CYCLE"
    assert interrupt.cycle_period == 5
    assert interrupt.cycle_repetitions == 3
    assert interrupt.cycle_tools == _TOOLS
    assert controller.awaiting_decision is True


def test_incident_style_single_read_cycle_is_detected_after_three_repetitions():
    controller = StageCognitiveController(
        stage=Stage.DIRECT.value,
        goal="Summarise the completed background job",
    )
    interrupt = None

    for repetition in range(3):
        interrupt = controller.observe(
            tool_name="file_read",
            arguments={"path": "report.md", "offset": 1, "limit": 1},
            output="# HASHI Wiki Pipeline Report",
            details={"smart_effect": "observed", "receipt_serial": repetition + 1},
            is_error=False,
        )
        if repetition < 2:
            assert interrupt is None

    assert interrupt is not None
    assert interrupt.code == "NO_NEW_INFORMATION_CYCLE"
    assert interrupt.cycle_period == 1
    assert interrupt.cycle_repetitions == 3
    assert interrupt.cycle_tools == ("file_read",)
    assert controller.awaiting_decision is True


@pytest.mark.parametrize(
    "legacy_options",
    [
        {},
        {"cognitive_control_enabled": False},
    ],
    ids=["current-adapter", "legacy-false-is-inert"],
)
@pytest.mark.parametrize(
    "stage",
    [
        Stage.DIRECT,
        Stage.EXECUTION,
    ],
)
@pytest.mark.asyncio
async def test_legacy_stage_provider_keeps_cycle_control_without_forcing_task_deltas(
    stage, legacy_options
):
    class Backend:
        def __init__(self):
            self.config = SimpleNamespace(extra={}, name="agent1", system_md=None)
            self.capabilities = SimpleNamespace(supports_tool_use=True)
            self.tool_registry = None
            self.sys_prompt = "configured agent persona"

        async def initialize(self):
            return True

        async def generate_response(self, prompt, request_id, **kwargs):
            del prompt, request_id, kwargs
            definitions = self.tool_registry.get_tool_definitions()
            assert definitions
            for definition in definitions:
                parameters = definition["function"]["parameters"]
                assert HASHI_TASK_DELTA_ARGUMENT not in parameters.get("required", [])
            assert "HASHI tool-boundary cognitive control" in self.sys_prompt
            assert "HASHI persistent TaskState" in self.sys_prompt
            return BackendResponse(text="stage complete", duration_ms=1)

        async def shutdown(self):
            return None

    class Manager:
        privacy_level = 1

        def __init__(self):
            self.backend = None

        def create_ephemeral_backend(self, engine, target_model=None):
            assert (engine, target_model) == ("openrouter-api", "configured/model")
            self.backend = Backend()
            return self.backend

    manager = Manager()
    provider = HashiStageProvider(
        backend_manager=manager,
        tool_registry=_Registry(("probe_a",)),
        **legacy_options,
    )

    response = await provider.invoke(
        ProviderProfile("premium", "openrouter-api", "configured/model"),
        _request(stage),
    )

    assert response.cognitive_control["version"] == 4
    assert response.cognitive_control["stage"] == stage.value
    assert response.cognitive_control["mode"] == "completed"


def test_stage_provider_has_no_cognitive_control_disable_switch():
    signature = inspect.signature(HashiStageProvider)
    assert "cognitive_control_enabled" not in signature.parameters

    # An older in-memory adapter may supply the retired keyword during the
    # first live hot reload. Its value is inert and creates no provider state.
    provider = HashiStageProvider(
        backend_manager=SimpleNamespace(),
        cognitive_control_enabled=False,
    )
    assert not hasattr(provider, "cognitive_control_enabled")

    with pytest.raises(TypeError, match="unexpected HashiStageProvider option"):
        HashiStageProvider(
            backend_manager=SimpleNamespace(),
            unrelated_option=False,
        )


def test_same_actions_with_changing_results_are_not_a_dead_cycle():
    controller = StageCognitiveController(stage="execution", goal="run evolving test")

    for cycle in range(4):
        for index, tool_name in enumerate(_TOOLS):
            assert (
                controller.observe(
                    tool_name=tool_name,
                    arguments={"target": index},
                    output=json.dumps({"cycle": cycle, "test_failures": 4 - cycle}),
                    details={"smart_effect": "observed"},
                    is_error=False,
                )
                is None
            )

    assert controller.awaiting_decision is False
    assert controller.snapshot()["interrupt_count"] == 0


def test_unchanged_polling_cycle_remains_available():
    controller = StageCognitiveController(stage="execution", goal="wait for job")

    for cycle in range(5):
        for tool_name in ("background_job_status", "background_job_tail"):
            assert (
                controller.observe(
                    tool_name=tool_name,
                    tool_profile="poll",
                    arguments={"job_id": "job-1"},
                    output=json.dumps({"status": "running", "output": "unchanged"}),
                    details={"smart_effect": "observed"},
                    is_error=False,
                )
                is None
            )

    assert controller.awaiting_decision is False
    assert controller.snapshot()["interrupt_count"] == 0


@pytest.mark.asyncio
async def test_legacy_inline_task_delta_is_accepted_stripped_and_evidence_bound():
    task_state = HERTaskState(goal="Resolve the evidence question")
    base = _Registry(("probe_a", "probe_b"))
    registry = _CognitiveControlToolRegistry(
        base,
        _request(Stage.DIRECT, task_state=task_state),
    )

    parameters = registry.get_tool_definitions()[0]["function"]["parameters"]
    assert HASHI_TASK_DELTA_ARGUMENT not in parameters.get("required", [])
    assert HASHI_TASK_DELTA_ARGUMENT not in parameters["properties"]

    first = await registry.execute(
        "probe_a",
        {
            "path": "first",
            HASHI_TASK_DELTA_ARGUMENT: {
                "delta_id": "planning-1",
                "add_questions": [
                    {"id": "q-source", "question": "Which source is authoritative?"}
                ],
                "set_focus": {
                    "target_id": "q-source",
                    "intent": "Identify the authoritative source",
                    "expected_change": "One source becomes evidence-backed",
                },
            },
        },
        "task-state-1",
    )
    assert base.calls[0][1] == {"path": "first"}
    assert "HASHI_TASK_STATE:" in first.output

    second = await registry.execute(
        "probe_b",
        {
            "path": "second",
            HASHI_TASK_DELTA_ARGUMENT: {
                "delta_id": "planning-2",
                "add_facts": [
                    {
                        "id": "f-source",
                        "claim": "The first source is authoritative.",
                        "evidence_refs": ["receipt-1"],
                    }
                ],
                "resolve_questions": [
                    {"id": "q-source", "evidence_refs": ["receipt-1"]}
                ],
            },
        },
        "task-state-2",
    )

    assert base.calls[1][1] == {"path": "second"}
    assert len(base.calls) == 2
    assert second.details["task_state_delta"]["meaningful_progress"] is True
    snapshot = task_state.snapshot()
    assert snapshot["facts"][0]["id"] == "f-source"
    assert snapshot["open_questions"][0]["status"] == "resolved"
    assert snapshot["model_delta_count"] == 2


@pytest.mark.asyncio
async def test_parallel_calls_with_one_delta_id_count_as_one_cognitive_boundary():
    task_state = HERTaskState(goal="Inspect independent sources in parallel")
    registry = _CognitiveControlToolRegistry(
        _Registry(),
        _request(Stage.EXECUTION, task_state=task_state),
    )
    shared_delta = {
        "delta_id": "parallel-turn-1",
        "set_focus": {
            "target_id": "q-sources",
            "intent": "Inspect the independent sources",
            "expected_change": "At least one source discriminates the options",
        },
    }

    for index, name in enumerate(("probe_a", "probe_b", "probe_c"), start=1):
        result = await registry.execute(
            name,
            {
                "target": index,
                HASHI_TASK_DELTA_ARGUMENT: shared_delta,
            },
            f"parallel-{index}",
        )
        assert "HASHI_COGNITIVE_INTERRUPT" not in result.output

    assert task_state.snapshot()["model_delta_count"] == 1
    assert task_state.stagnation_baseline_ready() is False
    assert registry.controller.snapshot()["progress_stall_count"] == 0


@pytest.mark.asyncio
async def test_varied_actions_with_unchanged_task_state_remain_advisory():
    task_state = HERTaskState(goal="Find one decisive fact")
    task_state.record_stage_completion(
        stage="planning",
        output={"success_criteria": ["A decisive fact is evidence-backed"]},
    )
    registry = _CognitiveControlToolRegistry(
        _Registry(),
        _request(Stage.EXECUTION, task_state=task_state),
    )

    result = None
    for index, name in enumerate(("probe_a", "probe_b", "probe_c"), start=1):
        result = await registry.execute(
            name,
            {
                "target": index,
                HASHI_TASK_DELTA_ARGUMENT: {
                    "delta_id": f"stalled-{index}",
                    "set_focus": {
                        "target_id": "q-decisive",
                        "intent": "Keep inspecting",
                        "expected_change": "A decisive fact appears",
                    },
                },
            },
            f"stalled-{index}",
        )

    assert result is not None
    assert "HASHI_COGNITIVE_INTERRUPT" not in result.output
    snapshot = registry.controller.snapshot()
    assert snapshot["interrupt_count"] == 0
    assert snapshot["progress_stall_count"] == 3
    assert snapshot["stagnation_signal_count"] == 1
    assert snapshot["stagnation_enforcement"] == "advisory_only"
    assert _tool_names(registry.get_tool_definitions()) == list(_TOOLS)


@pytest.mark.asyncio
async def test_evidence_progress_resets_stall_before_later_stagnation():
    task_state = HERTaskState(goal="Resolve a question, then finish")
    task_state.record_stage_completion(
        stage="planning",
        output={"success_criteria": ["The question is evidence-backed"]},
    )
    registry = _CognitiveControlToolRegistry(
        _Registry(),
        _request(Stage.EXECUTION, task_state=task_state),
    )

    first = await registry.execute(
        "probe_a",
        {
            "target": 1,
            HASHI_TASK_DELTA_ARGUMENT: {
                "delta_id": "progress-1",
                "add_questions": [{"id": "q1", "question": "What is true?"}],
            },
        },
        "progress-1",
    )
    assert "HASHI_COGNITIVE_INTERRUPT" not in first.output

    progressed = await registry.execute(
        "probe_b",
        {
            "target": 2,
            HASHI_TASK_DELTA_ARGUMENT: {
                "delta_id": "progress-2",
                "add_facts": [
                    {
                        "id": "f1",
                        "claim": "The first probe answered the question.",
                        "evidence_refs": ["receipt-1"],
                    }
                ],
                "resolve_questions": [{"id": "q1", "evidence_refs": ["receipt-1"]}],
            },
        },
        "progress-2",
    )
    assert "HASHI_COGNITIVE_INTERRUPT" not in progressed.output
    assert registry.controller.snapshot()["progress_stall_count"] == 0

    result = None
    for index, name in enumerate(("probe_c", "probe_d", "probe_e"), start=3):
        result = await registry.execute(
            name,
            {
                "target": index,
                HASHI_TASK_DELTA_ARGUMENT: {"delta_id": f"progress-{index}"},
            },
            f"progress-{index}",
        )

    assert result is not None
    assert "HASHI_COGNITIVE_INTERRUPT" not in result.output
    snapshot = registry.controller.snapshot()
    assert snapshot["progress_stall_count"] == 3
    assert snapshot["stagnation_signal_count"] == 1


@pytest.mark.asyncio
async def test_revised_direction_reopens_only_named_tools_and_repeat_escalates():
    base = _Registry()
    registry = _CognitiveControlToolRegistry(base, _request(Stage.DIRECT))

    for cycle in range(3):
        for index, name in enumerate(_TOOLS):
            result = await registry.execute(
                name,
                {"path": f"artifact-{index}"},
                f"call-{cycle}-{index}",
            )

    assert "HASHI_COGNITIVE_INTERRUPT" in result.output
    assert _tool_names(registry.get_tool_definitions()) == [COGNITIVE_DECISION_TOOL]

    decision = await registry.execute(
        COGNITIVE_DECISION_TOOL,
        {
            "decision": "REVISE_DIRECTION",
            "new_focus": "representation-agreement",
            "revised_direction": "Inspect a different representation.",
            "expected_change": "A representation-specific mismatch.",
            "stop_condition": "Stop after one pass or the first mismatch.",
            "requested_tools": list(_TOOLS),
        },
        "decision-1",
    )

    assert decision.is_error is False
    assert _tool_names(registry.get_tool_definitions()) == list(_TOOLS)

    for cycle in range(3):
        for index, name in enumerate(_TOOLS):
            result = await registry.execute(
                name,
                {"path": f"artifact-{index}"},
                f"repeat-{cycle}-{index}",
            )

    payload = registry.controller.interrupt_payload()
    assert payload["interrupt"]["code"] == "NO_MEANINGFUL_PROGRESS"
    assert payload["interrupt"]["repeated_after_intervention"] is True
    decision_schema = registry.get_tool_definitions()[0]
    assert decision_schema["function"]["parameters"]["properties"]["decision"][
        "enum"
    ] == ["FINALIZE", "BLOCKED"]

    blocked = await registry.execute(
        COGNITIVE_DECISION_TOOL,
        {"decision": "BLOCKED", "summary": "No distinct evidence is available."},
        "decision-2",
    )
    assert blocked.is_error is False
    assert registry.get_tool_definitions() == []
    assert registry.cognitive_final_response_required is True


def test_v1_new_hypothesis_payload_is_normalised_as_inflight_alias():
    controller = StageCognitiveController(stage="execution", goal="compatibility")
    for index in range(3):
        interrupt = controller.observe(
            tool_name="probe_a",
            arguments={"target": "same"},
            output="unchanged",
            details={"smart_effect": "observed"},
            is_error=False,
        )
    assert interrupt is not None

    decision, rejected = controller.decide(
        {
            "decision": "NEW_HYPOTHESIS",
            "hypothesis": "Inspect the alternate representation.",
            "unresolved_question": "Does the alternate representation differ?",
            "expected_distinct_evidence": "A representation-specific mismatch.",
            "stop_condition": "Stop after one alternate probe.",
            "requested_tools": ["probe_a"],
        },
        available_tools=["probe_a"],
    )

    assert rejected is False
    assert decision["decision"] == "REVISE_DIRECTION"
    assert decision["legacy_alias_used"] is True


@pytest.mark.asyncio
async def test_delegated_registry_keeps_authority_narrow_at_cognitive_boundary():
    base = _Registry(("probe_a", "probe_b"))
    delegated = _DelegatedToolRegistry(base, ["probe_a"], read_only=True)
    registry = _CognitiveControlToolRegistry(
        delegated,
        _request(Stage.EXECUTION),
    )

    for cycle in range(3):
        result = await registry.execute(
            "probe_a",
            {"path": "same-artifact"},
            f"delegated-{cycle}",
        )

    assert "HASHI_COGNITIVE_INTERRUPT" in result.output
    assert _tool_names(registry.get_tool_definitions()) == [COGNITIVE_DECISION_TOOL]
    assert [call[0] for call in base.calls] == ["probe_a"] * 3

    rejected = await registry.execute(
        COGNITIVE_DECISION_TOOL,
        {
            "decision": "REVISE_DIRECTION",
            "new_focus": "alternate-probe",
            "revised_direction": "Use the non-delegated probe.",
            "expected_change": "A different probe result.",
            "stop_condition": "One probe.",
            "requested_tools": ["probe_b"],
        },
        "delegated-decision",
    )

    assert rejected.is_error is True
    assert json.loads(rejected.output)["unknown_tools"] == ["probe_b"]
    assert _tool_names(registry.get_tool_definitions()) == [COGNITIVE_DECISION_TOOL]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision_payload", "expected_tools", "expected_decision"),
    [
        (
            {
                "decision": "REVISE_DIRECTION",
                "new_focus": "alternate-source",
                "revised_direction": "Inspect the alternate source.",
                "expected_change": "A different value.",
                "stop_condition": "One alternate inspection.",
                "requested_tools": ["probe_a"],
            },
            ["probe_a"],
            "REVISE_DIRECTION",
        ),
        (
            {
                "decision": "FINALIZE",
                "summary": "The repeated probes already answer the question.",
            },
            [],
            "FINALIZE",
        ),
    ],
)
async def test_hashi_gateway_tool_loop_enters_typed_decision_boundary(
    monkeypatch,
    tmp_path,
    decision_payload,
    expected_tools,
    expected_decision,
):
    config = SimpleNamespace(
        name="agent1",
        engine="hashi-api",
        model="gpt-5.6-luna",
        workspace_dir=tmp_path,
        system_md=None,
        extra={"effort": "low"},
    )
    global_config = SimpleNamespace(
        her_providers={
            "providers": {"hashi": {"base_url": "http://127.0.0.1:18805/v1"}}
        }
    )
    adapter = HashiApiAdapter(config, global_config)
    base = _Registry(("probe_a",))
    registry = _CognitiveControlToolRegistry(base, _request(Stage.EXECUTION))
    adapter.tool_registry = registry
    monkeypatch.setattr(adapter, "_ensure_client", lambda: None)

    payloads = []

    async def call_api_once(payload, headers, on_stream_event):
        del headers, on_stream_event
        payloads.append(payload)
        call_number = len(payloads)
        if call_number <= 3:
            return _APIResult(
                text="",
                tool_calls=[
                    {
                        "id": f"probe-{call_number}",
                        "type": "function",
                        "function": {"name": "probe_a", "arguments": "{}"},
                    }
                ],
                finish_reason="tool_calls",
            )
        if call_number == 4:
            assert [item["function"]["name"] for item in payload.get("tools", [])] == [
                COGNITIVE_DECISION_TOOL
            ]
            return _APIResult(
                text="",
                tool_calls=[
                    {
                        "id": "decision-1",
                        "type": "function",
                        "function": {
                            "name": COGNITIVE_DECISION_TOOL,
                            "arguments": json.dumps(decision_payload),
                        },
                    }
                ],
                finish_reason="tool_calls",
            )
        assert [
            item["function"]["name"] for item in payload.get("tools", [])
        ] == expected_tools
        return _APIResult(
            text="completed after a distinct cognitive decision",
            tool_calls=None,
            finish_reason="stop",
        )

    monkeypatch.setattr(adapter, "_call_api_once", call_api_once)

    response = await adapter.generate_response("finish safely", "request-1")

    assert response.is_success is True
    assert response.text == "completed after a distinct cognitive decision"
    assert len(payloads) == 5
    registry.note_provider_completion()
    state = registry.controller.snapshot()
    assert state["last_decision"] == expected_decision
    assert state["mode"] == "completed"
    assert any(
        "HASHI_COGNITIVE_INTERRUPT" in str(message.get("content") or "")
        for message in payloads[3]["messages"]
    )


@pytest.mark.asyncio
async def test_stage_provider_installs_control_and_exports_typed_state():
    base = _Registry()

    class Backend:
        def __init__(self):
            self.config = SimpleNamespace(extra={}, name="agent1", system_md=None)
            self.capabilities = SimpleNamespace(supports_tool_use=True)
            self.tool_registry = None
            self.sys_prompt = "configured agent persona"
            self.shutdown_called = False
            self.calls = 0

        def set_reasoning_enabled(self, enabled):
            del enabled

        async def initialize(self):
            return True

        async def generate_response(
            self,
            prompt,
            request_id,
            is_retry=False,
            silent=False,
            on_stream_event=None,
        ):
            del prompt, request_id, is_retry, silent, on_stream_event
            self.calls += 1
            if self.calls > 1:
                # The tool-free plain-language report the boundary owes the user.
                return BackendResponse(
                    text=json.dumps({"report": "I paused before confirming the plan."}),
                    duration_ms=1,
                    cost_usd=0.02,
                    structured_data={},
                )
            tool_parameters = self.tool_registry.get_tool_definitions()[0]["function"][
                "parameters"
            ]
            assert HASHI_TASK_DELTA_ARGUMENT not in tool_parameters.get("required", [])
            for cycle in range(3):
                for index, name in enumerate(_TOOLS):
                    await self.tool_registry.execute(
                        name,
                        {"path": f"artifact-{index}"},
                        f"provider-{cycle}-{index}",
                    )
            assert _tool_names(self.tool_registry.get_tool_definitions()) == [
                COGNITIVE_DECISION_TOOL
            ]
            return BackendResponse(
                text=json.dumps(
                    {
                        "disposition": "COMPLETED",
                        "summary": "The unchanged evidence is sufficient.",
                    }
                ),
                duration_ms=1,
                cost_usd=0.01,
                structured_data={
                    "disposition": "COMPLETED",
                    "summary": "The unchanged evidence is sufficient.",
                },
            )

        async def shutdown(self):
            self.shutdown_called = True

    class Manager:
        privacy_level = 1

        def __init__(self):
            self.backend = None

        def create_ephemeral_backend(self, engine, target_model=None):
            assert (engine, target_model) == ("openrouter-api", "configured/model")
            self.backend = Backend()
            return self.backend

    manager = Manager()
    provider = HashiStageProvider(
        backend_manager=manager,
        tool_registry=base,
    )

    response = await provider.invoke(
        ProviderProfile("premium", "openrouter-api", "configured/model"),
        _request(Stage.EXECUTION),
    )

    # Contract change: a stage paused at the boundary cannot keep the model's
    # unconfirmed completion claim beside the controller's paused state.
    assert "disposition" not in response.data
    assert response.data["cognitive_decision_required"] is True
    assert response.cognitive_control["mode"] == "final_response_required"
    assert response.cognitive_control["interrupt_count"] == 1
    assert response.cognitive_control["last_decision"] == "FINAL_RESPONSE_REQUIRED"
    # Contract change: a tool-free reply at the boundary is never the answer.
    # The stage hands back the controller report, not the model's raw text.
    assert "disposition" not in response.text
    assert response.text == "I paused before confirming the plan."
    # Three real provider calls ($0.01 + $0.02 + $0.02), each accounted exactly
    # once: the double-count bug added the last response a second time ($0.07).
    assert provider.cost_usd == pytest.approx(0.05)
    assert "HASHI tool-boundary cognitive control" in manager.backend.sys_prompt
    assert "HASHI persistent TaskState" in manager.backend.sys_prompt
    assert (
        response.cognitive_control["task_state"]["goal"]
        == _request(Stage.EXECUTION).goal
    )
    assert manager.backend.shutdown_called is True


@pytest.mark.asyncio
async def test_tool_free_stage_receives_same_task_state_without_control_tool():
    task_state = HERTaskState(goal="Choose the strategic direction")

    class Backend:
        def __init__(self):
            self.config = SimpleNamespace(extra={}, name="agent1", system_md=None)
            self.capabilities = SimpleNamespace(supports_tool_use=True)
            self.tool_registry = None
            self.sys_prompt = "configured agent persona"

        async def initialize(self):
            return True

        async def generate_response(self, prompt, request_id, **kwargs):
            del prompt, request_id, kwargs
            assert self.tool_registry is None
            return BackendResponse(
                text="strategy ready",
                duration_ms=1,
                structured_data={"summary": "strategy ready"},
            )

        async def shutdown(self):
            return None

    class Manager:
        privacy_level = 1

        def __init__(self):
            self.backend = Backend()

        def create_ephemeral_backend(self, engine, target_model=None):
            del engine, target_model
            return self.backend

    manager = Manager()
    provider = HashiStageProvider(
        backend_manager=manager,
        tool_registry=_Registry(),
    )
    request = replace(
        _request(Stage.DIRECT, task_state=task_state),
        allow_tools=False,
        allow_side_effects=False,
    )

    response = await provider.invoke(
        ProviderProfile("triage", "openrouter-api", "configured/model"),
        request,
    )

    assert "HASHI persistent TaskState" in manager.backend.sys_prompt
    assert "no tool-boundary delta" in manager.backend.sys_prompt
    assert "HASHI tool-boundary cognitive control" not in manager.backend.sys_prompt
    assert (
        response.cognitive_control["task_state"]["goal"]
        == task_state.snapshot()["goal"]
    )


class _WarningRegistry(_Registry):
    async def execute(self, name, arguments, tool_call_id=""):
        del name, arguments
        return ToolResult(
            tool_call_id=tool_call_id,
            output="same search result",
            is_error=False,
            details={
                "smart_repeat_warning": "same_result_repeated",
                "smart_warning": {
                    "code": "same_result_repeated",
                    "message": "This result is identical to the previous two calls.",
                    "suggested_action": "Continue only if another identical observation is necessary.",
                },
            },
        )


def test_smart_guidance_text_is_narrow():
    from tools.smart_tools import smart_warning_guidance as _smart_guidance_text

    assert _smart_guidance_text(None) == ""
    assert _smart_guidance_text({}) == ""
    assert _smart_guidance_text({"smart_repeat_warning": "not_actionable"}) == ""
    assert _smart_guidance_text({"smart_repeat_warning": []}) == ""
    text = _smart_guidance_text(
        {
            "smart_repeat_warning": "same_result_repeated",
            "smart_warning": {
                "code": "same_result_repeated",
                "message": "This result is identical.",
                "suggested_action": "Try a different query.",
            }
        }
    )
    assert "HASHI_SMART_GUIDANCE" in text
    assert "another identical observation" in text
    assert "Try a different query." not in text  # Tool-supplied prose is not elevated.


@pytest.mark.asyncio
async def test_smart_warning_guidance_reaches_model_followup():
    registry = _CognitiveControlToolRegistry(_WarningRegistry(), _request(Stage.EXECUTION))
    result = await registry.execute("file_search", {"query": "x"}, "call-1")
    # The provider receives the native output and a separate advisory.
    assert result.output == "same search result"
    from tools.smart_tools import smart_warning_guidance
    guidance = smart_warning_guidance(result.details)
    assert "HASHI_SMART_GUIDANCE" in guidance
    assert "identical" in guidance


@pytest.mark.asyncio
async def test_provider_followup_preserves_json_and_receives_separate_smart_guidance(
    monkeypatch, tmp_path,
):
    class JsonWarningRegistry(_WarningRegistry):
        async def execute(self, name, arguments, tool_call_id=""):
            result = await super().execute(name, arguments, tool_call_id)
            result.output = '{"status":"success","data":{"results":[]},"error":null}'
            return result

    config = SimpleNamespace(
        name="agent1", engine="hashi-api", model="gpt-5.6-luna",
        workspace_dir=tmp_path, system_md=None, extra={"effort": "low"},
    )
    global_config = SimpleNamespace(her_providers={
        "providers": {"hashi": {"base_url": "http://127.0.0.1:18805/v1"}}
    })
    adapter = HashiApiAdapter(config, global_config)
    adapter.tool_registry = _CognitiveControlToolRegistry(
        JsonWarningRegistry(("file_search",)), _request(Stage.EXECUTION),
    )
    monkeypatch.setattr(adapter, "_ensure_client", lambda: None)
    payloads = []

    async def call_api_once(payload, headers, on_stream_event):
        del headers, on_stream_event
        payloads.append(payload)
        if len(payloads) == 1:
            return _APIResult(
                text="", finish_reason="tool_calls",
                tool_calls=[{"id": "json-call", "type": "function", "function": {
                    "name": "file_search", "arguments": '{"query":"x"}',
                }}],
            )
        return _APIResult(text="complete", tool_calls=None, finish_reason="stop")

    monkeypatch.setattr(adapter, "_call_api_once", call_api_once)
    response = await adapter.generate_response("inspect", "request-json-guidance")
    assert response.is_success is True
    messages = payloads[1]["messages"]
    tool_message = next(message for message in messages if message.get("tool_call_id") == "json-call")
    assert tool_message["content"] == '{"status":"success","data":{"results":[]},"error":null}'
    assert json.loads(tool_message["content"])["data"]["results"] == []
    assert any(
        "HASHI_SMART_GUIDANCE" in str(message.get("content") or "")
        and "identical" in str(message.get("content") or "")
        and message.get("role") != "tool"
        for message in messages
    )


@pytest.mark.asyncio
async def test_default_registry_repeat_guidance_reaches_real_provider_followup(
    monkeypatch, tmp_path,
):
    from copy import deepcopy
    from adapters.her_v2_provider import _EvidenceRecordingToolRegistry
    from tools.registry import ToolRegistry

    (tmp_path / "unique-result.txt").write_text("safe", encoding="utf-8")
    request = _request(Stage.EXECUTION)
    base = ToolRegistry(["file_search"], tmp_path, tmp_path, {})
    assert base.smart_tools.enabled
    evidence = _EvidenceRecordingToolRegistry(
        base, request, model="fixture", provider="hashi-api",
    )
    control = _CognitiveControlToolRegistry(evidence, request)
    config = SimpleNamespace(
        name="agent1", engine="hashi-api", model="gpt-5.6-luna",
        workspace_dir=tmp_path, system_md=None, extra={"effort": "low"},
    )
    global_config = SimpleNamespace(her_providers={
        "providers": {"hashi": {"base_url": "http://127.0.0.1:18805/v1"}}
    })
    adapter = HashiApiAdapter(config, global_config)
    adapter.tool_registry = control
    monkeypatch.setattr(adapter, "_ensure_client", lambda: None)
    payloads = []

    async def call_api_once(payload, headers, on_stream_event):
        del headers, on_stream_event
        payloads.append(deepcopy(payload))
        if len(payloads) <= 3:
            return _APIResult(
                text="", finish_reason="tool_calls",
                tool_calls=[{"id": f"search-{len(payloads)}", "type": "function",
                    "function": {"name": "file_search",
                                 "arguments": '{"query":"unique-result"}'}}],
            )
        return _APIResult(text="complete", tool_calls=None, finish_reason="stop")

    monkeypatch.setattr(adapter, "_call_api_once", call_api_once)
    response = await adapter.generate_response("inspect", "request-real-registry")
    assert response.is_success is True
    assert len(payloads) == 4
    assert not any("HASHI_SMART_GUIDANCE" in str(message.get("content") or "")
                   for message in payloads[2]["messages"])
    final = payloads[3]["messages"]
    for index in range(1, 4):
        result = next(message for message in payloads[index]["messages"]
                      if message.get("tool_call_id") == f"search-{index}")
        native = json.loads(result["content"])
        assert native["status"] == "success"
        assert native["data"]["matches"][0]["path"].endswith("unique-result.txt")
        assert native["data"]["evidence_ref"]
    guidance = [message for message in final
                if message.get("role") != "tool"
                and "HASHI_SMART_GUIDANCE" in str(message.get("content") or "")]
    assert len(guidance) == 1
    assert "search-3" in guidance[0]["content"]
    assert "not a user request" in guidance[0]["content"]
    assert len(evidence.receipts) == 3
    audit = tmp_path / "tool_action_audit.jsonl"
    records = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
    for index in range(1, 4):
        assert [record["status"] for record in records
                if record["tool_call_id"] == f"search-{index}"] == ["started", "success"]


@pytest.mark.asyncio
async def test_the_report_window_withdraws_tools_at_the_execution_entry():
    """The tool-free report must hold at the execution gate, not only in the schemas."""

    base = _Registry(("probe_a",))
    registry = _CognitiveControlToolRegistry(base, _request(Stage.EXECUTION))

    # Control: an ordinary window advertises and admits the tool.
    assert registry.allowed_tool_names() == ("probe_a",)
    assert registry.is_allowed("probe_a") is True

    registry.set_report_only(True)

    # Permission surface is empty for the whole report window.
    assert registry.get_tool_definitions() == []
    assert registry.allowed_tool_names() == ()
    assert registry.is_allowed("probe_a") is False
    assert registry.is_allowed(COGNITIVE_DECISION_TOOL) is False

    # The dispatch entry refuses both an ordinary tool and the internal
    # decision: neither may run while the boundary report is being produced.
    ordinary = await registry.execute("probe_a", {})
    assert ordinary.is_error is True
    assert json.loads(ordinary.output)["code"] == "COGNITIVE_REPORT_ONLY"

    decision = await registry.execute(
        COGNITIVE_DECISION_TOOL,
        {"action": "finalize", "reason": "done"},
    )
    assert decision.is_error is True
    assert json.loads(decision.output)["code"] == "COGNITIVE_REPORT_ONLY"
    assert base.calls == []

    registry.set_report_only(False)
    assert registry.is_allowed("probe_a") is True
    assert registry.allowed_tool_names() == ("probe_a",)


@pytest.mark.asyncio
@pytest.mark.parametrize("revise", [False, True])
async def test_direct_gateway_report_preserves_verified_artifact(monkeypatch, tmp_path, revise):
    class ArtifactRegistry(_Registry):
        async def execute(self, name, arguments, tool_call_id=""):
            return ToolResult(
                tool_call_id=tool_call_id,
                output=json.dumps({
                    "status": "success",
                    "effect": "observed",
                    "data": {"artifact_id": "render-output-7", "raw_log": "private-log"},
                }),
                details={"artifact": "out/render-output-7.mp4"},
            )

    config = SimpleNamespace(
        name="agent1", engine="hashi-api", model="gpt-5.6-luna",
        workspace_dir=tmp_path, system_md=None, extra={"effort": "low"},
    )
    global_config = SimpleNamespace(her_providers={
        "providers": {"hashi": {"base_url": "http://127.0.0.1:18805/v1"}}
    })
    adapter = HashiApiAdapter(config, global_config)
    adapter.sys_prompt = "agent persona"

    def tool_call(name, arguments, call_id):
        return _APIResult(
            text="", finish_reason="tool_calls",
            tool_calls=[{"id": call_id, "type": "function", "function": {
                "name": name, "arguments": json.dumps(arguments),
            }}],
        )

    calls = 0
    report_requests = []

    async def call_api_once(payload, headers, on_stream_event):
        nonlocal calls
        calls += 1
        prompt = "\n".join(str(message.get("content") or "") for message in payload["messages"])
        if "Reply with one JSON object and nothing else" in prompt:
            assert not payload.get("tools")
            report_requests.append(prompt)
            text = (
                "Verified artifact render-output-7. I paused further checks."
                if "out/render-output-7.mp4" in prompt
                else "No verified artifact available."
            )
            return _APIResult(text=json.dumps({"report": text}), finish_reason="stop", tool_calls=None)
        if calls <= 3:
            return tool_call("probe_a", {}, f"probe-{calls}")
        if revise and calls == 5:
            return tool_call(COGNITIVE_DECISION_TOOL, {
                "decision": "REVISE_DIRECTION",
                "new_focus": "alternate inspection",
                "revised_direction": "Check the output on disk.",
                "expected_change": "A confirmed output location.",
                "stop_condition": "Stop after the first inspection.",
                "requested_tools": ["probe_a"],
            }, "revise-1")
        if revise and calls > 5:
            raise RuntimeError("isolated upstream failure after direction revision")
        return _APIResult(text="still checking", finish_reason="stop", tool_calls=None)

    monkeypatch.setattr(adapter, "_call_api_once", call_api_once)
    monkeypatch.setattr(adapter, "_stream_api_once", call_api_once)
    manager = SimpleNamespace(privacy_level=1, create_ephemeral_backend=lambda *a, **k: adapter)
    provider = HashiStageProvider(backend_manager=manager, tool_registry=ArtifactRegistry(("probe_a",)))

    response = await provider.invoke(
        ProviderProfile("premium", "hashi-api", "gpt-5.6-luna"), _request(Stage.DIRECT),
    )

    assert len(report_requests) == 1
    report = report_requests[0]
    assert "out/render-output-7.mp4" in report
    assert "private-log" not in report
    assert ("Check the output on disk." in report) is revise
    assert response.text == "Verified artifact render-output-7. I paused further checks."
