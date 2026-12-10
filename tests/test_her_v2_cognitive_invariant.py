"""Regression: HER v3 cognitive-boundary invariants and legitimate polling.

Two field defects drove these cases (RTX Spark, local qwen4-35b/Iris):

1. A stage held at ``awaiting_decision`` that returned no tool call had its raw
   text handed to the user as the answer (including unstructured
   ``<tool_call>`` markup) and the run ended silently.
2. A legitimate external wait (render queue polled three times, every sample
   still ``running``) was classified as a dead loop, so the tools were taken
   away from a job that was simply slow.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import adapters.her_v2_provider as her_v2_provider
from adapters.her_v2_provider import HashiStageProvider
from orchestrator.her_v2.cognitive_control import (
    COGNITIVE_DECISION_TOOL,
    StageCognitiveController,
)


def _observe(
    controller: StageCognitiveController,
    *,
    details: dict | None = None,
    output: str = "queued",
    tool_name: str = "video_status",
    tool_profile: str = "generic",
    is_error: bool = False,
):
    return controller.observe(
        tool_name=tool_name,
        arguments={"job": "render-1"},
        output=output,
        details=details or {},
        is_error=is_error,
        tool_profile=tool_profile,
    )


def _drive_to_boundary(controller: StageCognitiveController) -> None:
    """Repeat one non-waiting tool until the hard boundary fires."""

    for _ in range(3):
        _observe(controller, details={"status": "done"}, output="same", tool_name="bash")
    assert controller.awaiting_decision is True


def test_a_tool_free_reply_at_the_boundary_is_never_the_answer() -> None:
    controller = StageCognitiveController(stage="outcome", goal="finish the render")
    _drive_to_boundary(controller)

    # The model answered with raw markup and no tool call.
    assert controller.note_provider_completion() == "CORRECTION_REQUIRED"
    # The boundary is still in force: the tools are not handed back yet.
    assert controller.awaiting_decision is True

    assert controller.note_provider_completion() == "FINAL_RESPONSE_REQUIRED"
    assert controller.final_response_required is True
    assert controller.awaiting_decision is False

    report = controller.final_response_message()
    assert "tool-call text" in report
    assert "<tool_call" not in report
    assert COGNITIVE_DECISION_TOOL not in report

    # Folding the final report ends the stage cleanly.
    controller.note_provider_completion()
    snapshot = controller.snapshot()
    assert snapshot["mode"] == "completed"
    assert snapshot["correction_sent"] is True


def test_a_structured_decision_still_completes_without_a_correction() -> None:
    controller = StageCognitiveController(stage="outcome", goal="finish the render")
    _drive_to_boundary(controller)

    payload, _followup = controller.decide(
        {"decision": "FINALIZE"}, available_tools=("bash",)
    )
    assert payload["status"] == "accepted", payload
    assert controller.awaiting_decision is False
    assert controller.final_response_required is True
    assert controller.snapshot()["correction_sent"] is False


def _observe_job(controller: StageCognitiveController, job: str, **kwargs) -> None:
    controller.observe(
        tool_name="video_status",
        arguments={"job": job},
        output=kwargs.pop("output", "sampling"),
        details=kwargs.pop("details", {"status": "running"}),
        is_error=False,
    )


def test_an_active_external_wait_earns_a_reminder_and_a_longer_window() -> None:
    controller = StageCognitiveController(stage="outcome", goal="wait for 8 clips")

    for _ in range(3):
        _observe(controller, details={"status": "running"}, output="sampling")

    # The repeat was a legitimate wait: reminder instead of a boundary.
    assert controller.awaiting_decision is False
    reminder = controller.take_soft_reminder()
    assert "HASHI_COGNITIVE_REMINDER" in reminder
    assert "video_status" in reminder
    assert controller.take_soft_reminder() == ""

    # The sample right after the reminder is still a wait, not a dead loop: the
    # window belongs to the job and only ends after its own repeat budget.
    _observe(controller, details={"status": "running"}, output="sampling")
    assert controller.awaiting_decision is False
    _observe(controller, details={"status": "running"}, output="sampling")
    assert controller.awaiting_decision is False

    # Only the fourth repeat of this job is evidence enough to stop it.
    _observe(controller, details={"status": "running"}, output="sampling")
    assert controller.awaiting_decision is True


def test_a_second_active_job_gets_its_own_window() -> None:
    controller = StageCognitiveController(stage="outcome", goal="wait for 8 clips")

    # The first job spends the reminder it was given.
    for _ in range(3):
        _observe_job(controller, "render-a")
    assert controller.awaiting_decision is False
    controller.take_soft_reminder()

    # A different job in the same stage must not inherit its exhausted window.
    for _ in range(3):
        _observe_job(controller, "render-b")

    assert controller.awaiting_decision is False
    reminder = controller.take_soft_reminder()
    assert "HASHI_COGNITIVE_REMINDER" in reminder
    assert "video_status" in reminder


def test_a_wait_reported_only_in_the_body_still_earns_the_reminder() -> None:
    controller = StageCognitiveController(stage="outcome", goal="wait for 8 clips")

    # Production render tools often return the queue state in the body only.
    for _ in range(3):
        _observe(
            controller,
            details={},
            output='{"job": "render-1", "status": "running"}',
        )

    assert controller.awaiting_decision is False
    assert "HASHI_COGNITIVE_REMINDER" in controller.take_soft_reminder()


def test_a_nested_job_payload_still_counts_as_an_active_wait() -> None:
    controller = StageCognitiveController(stage="outcome", goal="wait for 8 clips")

    for _ in range(3):
        _observe(
            controller,
            details={"job": {"status": "queued", "id": "render-1"}},
            output="still waiting",
        )

    assert controller.awaiting_decision is False
    assert "HASHI_COGNITIVE_REMINDER" in controller.take_soft_reminder()


def test_a_non_waiting_tool_cycle_still_reaches_the_boundary_at_once() -> None:
    controller = StageCognitiveController(stage="outcome", goal="finish the render")
    _drive_to_boundary(controller)
    assert controller.take_soft_reminder() == ""
    assert controller.snapshot()["interrupt_count"] == 1


class _Fail:
    """Marker: the provider call answers unsuccessfully."""


class _FailedReply:
    """Marker: the call answers unsuccessfully after costing money."""

    def __init__(self, cost: float = 0.0) -> None:
        self.cost = cost


_CONTROLLER_REPORT = "Plain language report about the paused step."


def _report(text: str) -> str:
    """The contracted reporting shape the boundary accepts."""

    return json.dumps({"report": text})


class _Registry:
    """Minimal stand-in for _CognitiveControlToolRegistry in the settle path."""

    def __init__(self, verdicts: list[str]) -> None:
        self._verdicts = list(verdicts)
        self.corrections: list[str] = []
        self.report_requests = 0

    def note_provider_completion(self) -> str:
        return self._verdicts.pop(0) if self._verdicts else ""

    def correction_instruction(self) -> str:
        self.corrections.append("sent")
        return "HASHI_COGNITIVE_CORRECTION: submit the structured decision."

    def final_response_instruction(self) -> str:
        self.report_requests += 1
        return "HASHI_FINAL_RESPONSE_REQUIRED: report in plain language."

    def final_response_message(self) -> str:
        return _CONTROLLER_REPORT

    def set_report_only(self, value: bool) -> None:
        self.report_only = bool(value)

    def get_tool_definitions(self, tiers=None):
        # Mirrors the live registry: the report call must see no tools at all.
        return [] if getattr(self, "report_only", False) else [{"name": "probe_a"}]


class _Backend:
    """Provider double: one scripted answer per call, in order."""

    def __init__(self, answers: list) -> None:
        self._answers = list(answers)
        self.prompts: list[str] = []

    async def generate_response(self, prompt, identity, **kwargs):
        self.prompts.append(prompt)
        answer = self._answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if answer is _Fail:
            return SimpleNamespace(
                is_success=False,
                text="",
                usage=None,
                cost_usd=0.0,
                tool_call_count=0,
            )
        if isinstance(answer, _FailedReply):
            return SimpleNamespace(
                is_success=False,
                text="",
                usage=None,
                cost_usd=answer.cost,
                tool_call_count=0,
            )
        if isinstance(answer, SimpleNamespace):
            return answer
        if isinstance(answer, tuple):
            text, cost = answer
        else:
            text, cost = answer, 0.0
        return SimpleNamespace(
            is_success=True,
            text=text,
            usage=SimpleNamespace(
                input_tokens=1, output_tokens=1, thinking_tokens=0
            ),
            cost_usd=cost,
            tool_call_count=0,
            tool_loop_count=0,
        )


def _provider() -> HashiStageProvider:
    provider = HashiStageProvider.__new__(HashiStageProvider)
    provider.usage = SimpleNamespace(
        input_tokens=0, output_tokens=0, thinking_tokens=0
    )
    provider.cost_usd = 0.0
    provider.tool_call_count = 0
    provider.tool_loop_count = 0
    provider.line_items = []
    provider._record_usage_line_item = lambda **kwargs: provider.line_items.append(
        kwargs
    )
    return provider


def _request() -> SimpleNamespace:
    return SimpleNamespace(
        turn_id="turn-1",
        request_ref="request-1",
        invocation_id="invocation-1",
        attempt=1,
        stage=SimpleNamespace(value="outcome"),
    )


def _profile() -> SimpleNamespace:
    return SimpleNamespace(engine="local", model="qwen4")


def _first_response(text: str, cost: float = 0.0) -> SimpleNamespace:
    return SimpleNamespace(
        is_success=True,
        text=text,
        usage=SimpleNamespace(input_tokens=1, output_tokens=1, thinking_tokens=0),
        cost_usd=cost,
        tool_call_count=0,
        tool_loop_count=0,
    )


RAW_MARKUP = 'I will check. <tool_call>{"name":"video_status"}</tool_call>'


@pytest.mark.asyncio
async def test_the_stage_replays_once_and_returns_the_controller_report() -> None:
    backend = _Backend([RAW_MARKUP, _report("I paused to confirm the render plan.")])
    registry = _Registry(["CORRECTION_REQUIRED", "FINAL_RESPONSE_REQUIRED"])
    provider = _provider()

    response, text, settled = await HashiStageProvider._settle_cognitive_completion(
        provider,
        backend=backend,
        stage_prompt="stage prompt",
        generation_kwargs={},
        request=_request(),
        profile=_profile(),
        response=_first_response(RAW_MARKUP),
        registry=registry,
    )

    # Exactly one corrective replay, then exactly one tool-free report.
    assert len(backend.prompts) == 2
    assert "HASHI_COGNITIVE_CORRECTION" in backend.prompts[0]
    assert "HASHI_FINAL_RESPONSE_REQUIRED" in backend.prompts[1]
    assert backend.prompts[0].startswith("stage prompt")
    assert registry.report_requests == 1

    # The user-facing text is the plain-language report, never the raw markup.
    assert text == "I paused to confirm the render plan."
    assert "<tool_call" not in (text or "")
    assert response.is_success is True
    assert settled is True


@pytest.mark.asyncio
async def test_a_failed_correction_never_leaks_the_first_text() -> None:
    backend = _Backend([_Fail, _report("I paused before the render plan was confirmed.")])
    registry = _Registry(["CORRECTION_REQUIRED", "FINAL_RESPONSE_REQUIRED"])
    provider = _provider()

    response, text, settled = await HashiStageProvider._settle_cognitive_completion(
        provider,
        backend=backend,
        stage_prompt="stage prompt",
        generation_kwargs={},
        request=_request(),
        profile=_profile(),
        response=_first_response(RAW_MARKUP),
        registry=registry,
    )

    assert response.text == RAW_MARKUP  # the first call is still what happened
    assert text == "I paused before the render plan was confirmed."
    assert "<tool_call" not in (text or "")
    assert settled is True


@pytest.mark.asyncio
async def test_a_correction_that_raises_never_leaks_the_first_text() -> None:
    backend = _Backend([RuntimeError("provider down"), _report("I stopped before deciding.")])
    registry = _Registry(["CORRECTION_REQUIRED", "FINAL_RESPONSE_REQUIRED"])
    provider = _provider()

    _, text, settled = await HashiStageProvider._settle_cognitive_completion(
        provider,
        backend=backend,
        stage_prompt="stage prompt",
        generation_kwargs={},
        request=_request(),
        profile=_profile(),
        response=_first_response(RAW_MARKUP),
        registry=registry,
    )

    assert text == "I stopped before deciding."
    assert "<tool_call" not in (text or "")
    assert settled is True


@pytest.mark.asyncio
async def test_a_report_that_still_calls_a_tool_falls_back_to_the_template() -> None:
    reported = SimpleNamespace(
        is_success=True,
        text='<tool_call>{"name":"video_status"}</tool_call>',
        usage=SimpleNamespace(input_tokens=1, output_tokens=1, thinking_tokens=0),
        cost_usd=0.0,
        tool_call_count=1,
        tool_loop_count=0,
        tool_calls=[{"name": "video_status"}],
    )
    backend = _Backend([_Fail, reported])
    registry = _Registry(["CORRECTION_REQUIRED", "FINAL_RESPONSE_REQUIRED"])
    provider = _provider()

    _, text, _ = await HashiStageProvider._settle_cognitive_completion(
        provider,
        backend=backend,
        stage_prompt="stage prompt",
        generation_kwargs={},
        request=_request(),
        profile=_profile(),
        response=_first_response(RAW_MARKUP),
        registry=registry,
    )

    assert text == "Plain language report about the paused step."


@pytest.mark.asyncio
async def test_a_legitimate_finalize_keeps_the_models_own_answer() -> None:
    # Control: once a structured FINALIZE is recorded the model's own reply is
    # the answer, so the settle path must not substitute anything.
    registry = _Registry(["FINALIZE"])
    provider = _provider()
    response = _first_response("the finished answer")

    returned, text, settled = await HashiStageProvider._settle_cognitive_completion(
        provider,
        backend=_Backend([]),
        stage_prompt="stage prompt",
        generation_kwargs={},
        request=_request(),
        profile=_profile(),
        response=response,
        registry=registry,
    )

    assert text is None
    assert returned.text == "the finished answer"
    assert settled is True
    assert registry.report_requests == 0


@pytest.mark.asyncio
async def test_each_real_provider_call_is_accounted_once() -> None:
    # Red proof for the double count: initial $0.01, correction $0.03, the
    # tool-free report $0.02 must total $0.06, not $0.06 for the correction
    # alone.  Every call also has to reach the usage ledger once.
    backend = _Backend(
        [("correction reply", 0.03), ("report reply", 0.02)]
    )
    registry = _Registry(["CORRECTION_REQUIRED", "FINAL_RESPONSE_REQUIRED"])
    provider = _provider()

    await HashiStageProvider._settle_cognitive_completion(
        provider,
        backend=backend,
        stage_prompt="stage prompt",
        generation_kwargs={},
        request=_request(),
        profile=_profile(),
        response=_first_response(RAW_MARKUP, cost=0.01),
        registry=registry,
    )

    assert provider.cost_usd == pytest.approx(0.06)
    assert provider.usage.output_tokens == 3
    assert len(provider.line_items) == 2
    assert [item["recovery_kind"] for item in provider.line_items] == [
        "cognitive_correction",
        "cognitive_report",
    ]
    assert [item["phase"] for item in provider.line_items] == ["outcome", "outcome"]


@pytest.mark.asyncio
async def test_a_paused_stage_never_reports_an_unconfirmed_completion() -> None:
    registry = _Registry(["FINAL_RESPONSE_REQUIRED"])
    provider = _provider()
    response = _first_response("done")
    response.structured_data = {"disposition": "COMPLETED", "note": "kept"}

    paused = await HashiStageProvider._settle_cognitive_completion(
        provider,
        backend=_Backend([_report("I paused for the decision.")]),
        stage_prompt="stage prompt",
        generation_kwargs={},
        request=_request(),
        profile=_profile(),
        response=response,
        registry=registry,
    )

    returned, text, _ = paused
    assert text == "I paused for the decision."
    data = her_v2_provider._paused_structured_data(returned)
    assert "disposition" not in data
    assert data["cognitive_decision_required"] is True
    assert data["note"] == "kept"


def test_a_real_poll_profile_still_earns_its_reminder() -> None:
    """A production poll profile is a repeat; the wait window decides, not the name."""

    controller = StageCognitiveController(stage="outcome", goal="wait for 8 clips")

    for _ in range(3):
        _observe(
            controller,
            details={"status": "running"},
            output="running",
            tool_name="background_job_status",
            tool_profile="poll",
        )

    assert controller.awaiting_decision is False
    assert "HASHI_COGNITIVE_REMINDER" in controller.take_soft_reminder()


def test_a_failed_result_never_extends_the_wait_window() -> None:
    """A failed call is not a progressing job, whatever its body quotes."""

    controller = StageCognitiveController(stage="outcome", goal="wait for 8 clips")

    for _ in range(3):
        controller.observe(
            tool_name="http_request",
            arguments={"url": "http://127.0.0.1/status"},
            output="cached status: running",
            details={"status": "error"},
            is_error=True,
            tool_profile="poll",
        )

    assert controller.awaiting_decision is True
    assert controller.take_soft_reminder() == ""


def test_a_result_that_declares_its_own_status_ignores_a_cached_body() -> None:
    """`status: done` wins over an old `status: running` quoted in the body."""

    controller = StageCognitiveController(stage="outcome", goal="finish")

    for _ in range(3):
        _observe(
            controller,
            details={"status": "done"},
            output="cached status: running",
            tool_name="http_request",
        )

    assert controller.awaiting_decision is True


@pytest.mark.asyncio
async def test_a_committed_decision_with_a_failed_follow_up_never_returns_raw_text() -> None:
    """P1: the decision tool succeeded, then the same call failed.

    The controller commits the decision and reports the stage as completed. The
    stage must still return the controller's own report, not the first raw text,
    and the failed call's cost must reach the ledger.
    """

    backend = _Backend(
        [
            _FailedReply(cost=0.03),
            (_report("Plain language report about the paused step."), 0.02),
        ]
    )
    # First completion asks for a correction; the second reports the decision
    # already committed (no further verdict), so only the recovered flag can
    # keep the raw text away from the user.
    registry = _Registry(["CORRECTION_REQUIRED", ""])
    provider = _provider()

    response, text, settled = await HashiStageProvider._settle_cognitive_completion(
        provider,
        backend=backend,
        stage_prompt="stage prompt",
        generation_kwargs={},
        request=_request(),
        profile=_profile(),
        response=_first_response(RAW_MARKUP, cost=0.01),
        registry=registry,
    )

    assert settled is True
    assert text == "Plain language report about the paused step."
    assert "<tool_call" not in (text or "")

    kinds = [item["recovery_kind"] for item in provider.line_items]
    assert kinds.count("cognitive_correction") == 1
    assert round(provider.cost_usd, 2) == 0.06


@pytest.mark.asyncio
async def test_a_report_that_mentions_the_tool_syntax_is_still_delivered() -> None:
    """No content-level blocking: mentioning the tool syntax is still a report."""

    backend = _Backend(
        [
            "Correction acknowledged.",
            (_report("Call hashi_cognitive_decision with <tool_call> only when stuck."), 0.02),
        ]
    )
    registry = _Registry(["CORRECTION_REQUIRED", "FINAL_RESPONSE_REQUIRED"])
    provider = _provider()

    _, text, settled = await HashiStageProvider._settle_cognitive_completion(
        provider,
        backend=backend,
        stage_prompt="stage prompt",
        generation_kwargs={},
        request=_request(),
        profile=_profile(),
        response=_first_response(RAW_MARKUP),
        registry=registry,
    )

    assert settled is True
    assert text is not None and "hashi_cognitive_decision" in text

@pytest.mark.asyncio
async def test_a_report_that_falls_back_to_tool_markup_becomes_the_controller_text() -> None:
    """The parse fallback hands back bare markup; that is not a report.

    The upstream falls back to plain text when it cannot parse a tool call, so
    both the first answer and the report arrive as unstructred ``<tool_call>``
    markup with ``tool_calls=[]``.  The stage must answer with the controller's
    own text instead of passing that markup on.
    """

    backend = _Backend(["I will just talk.", RAW_MARKUP])
    registry = _Registry(["CORRECTION_REQUIRED", "FINAL_RESPONSE_REQUIRED"])
    provider = _provider()

    _, text, settled = await HashiStageProvider._settle_cognitive_completion(
        provider,
        backend=backend,
        stage_prompt="stage prompt",
        generation_kwargs={},
        request=_request(),
        profile=_profile(),
        response=_first_response(RAW_MARKUP),
        registry=registry,
    )

    assert settled is True
    assert text == _CONTROLLER_REPORT
    assert "<tool_call" not in (text or "")


@pytest.mark.asyncio
async def test_a_report_in_free_prose_is_not_trusted_without_the_contract() -> None:
    """A prose answer cannot be verified, so the controller text answers."""

    backend = _Backend(["I will just talk.", "Still rendering, about 30 percent left."])
    registry = _Registry(["CORRECTION_REQUIRED", "FINAL_RESPONSE_REQUIRED"])
    provider = _provider()

    _, text, settled = await HashiStageProvider._settle_cognitive_completion(
        provider,
        backend=backend,
        stage_prompt="stage prompt",
        generation_kwargs={},
        request=_request(),
        profile=_profile(),
        response=_first_response(RAW_MARKUP),
        registry=registry,
    )

    assert settled is True
    assert text == _CONTROLLER_REPORT


@pytest.mark.asyncio
async def test_the_report_call_is_tool_free_even_when_a_revision_reopened_them() -> None:
    """A committed REVISE_DIRECTION reopens tools; the report must still be bare.

    The report prompt cannot restrict tools, so the registry has to be emptied
    for that call on every entry path.
    """

    registry = _Registry(["CORRECTION_REQUIRED", "FINAL_RESPONSE_REQUIRED"])
    seen: list[tuple[bool, bool]] = []

    class _WatchingBackend(_Backend):
        async def generate_response(self, prompt, identity, **kwargs):
            seen.append(
                (
                    "JSON object" in prompt,
                    bool(registry.get_tool_definitions()),
                )
            )
            return await super().generate_response(prompt, identity, **kwargs)

    backend = _WatchingBackend(["I will just talk.", _report("Still rendering the clip.")])
    provider = _provider()

    _, text, settled = await HashiStageProvider._settle_cognitive_completion(
        provider,
        backend=backend,
        stage_prompt="stage prompt",
        generation_kwargs={},
        request=_request(),
        profile=_profile(),
        response=_first_response(RAW_MARKUP),
        registry=registry,
    )

    assert settled is True
    assert text == "Still rendering the clip."
    # The report call carried the contract prompt and saw an empty tool set.
    assert seen[-1] == (True, False)
    # Outside the report the registry still hands the tools back.
    assert registry.get_tool_definitions() == [{"name": "probe_a"}]


def test_the_report_brief_names_what_the_stage_already_did() -> None:
    """The report may cite what ran, which job is watched and why it paused."""

    controller = StageCognitiveController(stage="tool", goal="render the clip")
    _poll_report_job(controller, "render-1", "running")

    brief = controller.report_brief()

    assert "- stage: tool" in brief
    assert "tool calls since the last direction change: 1" in brief
    assert "jobs still being watched: render-1" in brief


def test_the_report_brief_carries_the_verified_artifact() -> None:
    """A named artifact the tool reported is what the report can cite."""

    controller = StageCognitiveController(stage="tool", goal="render the clip")
    controller.observe(
        tool_name="video_render",
        arguments={"clip": "clip-1"},
        output="{}",
        details={"status": "done", "artifact": "out/clip.mp4"},
        is_error=False,
        tool_profile="native",
    )

    brief = controller.report_brief()

    assert "video_render (native): ok - out/clip.mp4" in brief


def test_the_report_brief_keeps_evidence_across_a_direction_change() -> None:
    """Accepting a revision clears the cycle history, not what already ran."""

    controller = StageCognitiveController(stage="tool", goal="render the clip")
    _drive_to_boundary(controller)
    assert len(controller._history) == 3

    decision, _ = controller.decide(
        {
            "decision": "REVISE_DIRECTION",
            "new_focus": "the alternate artifact",
            "revised_direction": "Inspect the alternate artifact.",
            "expected_change": "A different artifact.",
            "stop_condition": "One alternate inspection.",
            "requested_tools": ["probe_a"],
        },
        available_tools=["probe_a"],
    )

    assert decision.get("status") == "accepted", decision
    # The revision wiped the loop-detection history...
    assert len(controller._history) == 0

    brief = controller.report_brief()

    # ...but the report can still say what this stage verified.
    assert "- tool calls since the last direction change: 0" in brief
    assert "verified results so far" in brief
    assert "bash (generic): ok - done" in brief


async def test_the_report_request_carries_this_stage_progress() -> None:
    """A tool-free report is a fresh call, so the stage facts must be in it."""

    class _BriefRegistry(_Registry):
        def __init__(self, verdicts: list[str], brief: str) -> None:
            super().__init__(verdicts)
            self._brief = brief

        def report_brief(self) -> str:
            return self._brief

    registry = _BriefRegistry(
        ["CORRECTION_REQUIRED", "FINAL_RESPONSE_REQUIRED"],
        "- jobs still being watched: render-1",
    )
    prompts: list[str] = []

    class _RecordingBackend(_Backend):
        async def generate_response(self, prompt, identity, **kwargs):
            prompts.append(prompt)
            return await super().generate_response(prompt, identity, **kwargs)

    backend = _RecordingBackend(
        ["I will just talk.", _report("Still rendering the clip.")]
    )
    provider = _provider()

    _, text, settled = await HashiStageProvider._settle_cognitive_completion(
        provider,
        backend=backend,
        stage_prompt="stage prompt",
        generation_kwargs={},
        request=_request(),
        profile=_profile(),
        response=_first_response(RAW_MARKUP),
        registry=registry,
    )

    assert settled is True
    assert text == "Still rendering the clip."
    assert "jobs still being watched: render-1" in prompts[-1]
    assert "JSON object" in prompts[-1]


async def test_the_report_request_carries_verified_evidence_after_a_revision() -> None:
    """The report is a fresh call, so the cited facts must be in its prompt."""

    controller = StageCognitiveController(stage="tool", goal="render the clip")
    _drive_to_boundary(controller)
    decision, _ = controller.decide(
        {
            "decision": "REVISE_DIRECTION",
            "new_focus": "the alternate artifact",
            "revised_direction": "Inspect the alternate artifact.",
            "expected_change": "A different artifact.",
            "stop_condition": "One alternate inspection.",
            "requested_tools": ["probe_a"],
        },
        available_tools=["probe_a"],
    )
    assert decision.get("status") == "accepted", decision
    brief = controller.report_brief()
    assert "bash (generic): ok - done" in brief

    class _BriefRegistry(_Registry):
        def report_brief(self) -> str:
            return brief

    registry = _BriefRegistry(["CORRECTION_REQUIRED", "FINAL_RESPONSE_REQUIRED"])
    prompts: list[str] = []

    class _RecordingBackend(_Backend):
        async def generate_response(self, prompt, identity, **kwargs):
            prompts.append(prompt)
            return await super().generate_response(prompt, identity, **kwargs)

    backend = _RecordingBackend(
        ["I will just talk.", _report("Finished the render.")]
    )
    provider = _provider()

    _, text, settled = await HashiStageProvider._settle_cognitive_completion(
        provider,
        backend=backend,
        stage_prompt="stage prompt",
        generation_kwargs={},
        request=_request(),
        profile=_profile(),
        response=_first_response(RAW_MARKUP),
        registry=registry,
    )

    assert settled is True
    assert text == "Finished the render."
    assert "verified results so far" in prompts[-1]
    assert "bash (generic): ok - done" in prompts[-1]
    assert "JSON object" in prompts[-1]


def _poll_report_job(controller, job_id, state, *, is_error=False, returned_id=None):
    controller.observe(
        tool_name="background_job_status",
        arguments={"job_id": job_id},
        output=json.dumps({"job_id": returned_id or job_id, "state": state}),
        details={},
        is_error=is_error,
        tool_profile="poll",
    )


def test_report_uses_latest_background_job_status() -> None:
    controller = StageCognitiveController(stage="direct", goal="watch two jobs")

    for _ in range(3):
        _poll_report_job(controller, "render-1", "running")
    _poll_report_job(controller, "render-2", "running")
    _poll_report_job(controller, "render-2", "completed", is_error=True)
    _poll_report_job(controller, "render-1", "completed", returned_id="wrong-job")
    assert "jobs still being watched: render-1, render-2" in controller.report_brief()
    _poll_report_job(controller, "render-1", "completed")
    brief = controller.report_brief()
    assert "jobs still being watched: render-2" in brief
    assert "render-1" not in brief
    _poll_report_job(controller, "render-2", "succeeded")
    assert "jobs still being watched" not in controller.report_brief()


def test_report_preserves_distinct_artifacts_through_repeated_polling() -> None:
    controller = StageCognitiveController(stage="direct", goal="render the clips")
    for clip in ("first", "second"):
        controller.observe(
            tool_name="video_render",
            arguments={"clip": clip},
            output="{}",
            details={"artifact": f"out/{clip}.mp4", "status": "done"},
            is_error=False,
        )
    for _ in range(6):
        _poll_report_job(controller, "sample-render", "running")

    assert controller.awaiting_decision
    brief = controller.report_brief()
    assert "jobs still being watched: sample-render" in brief
    assert brief.count("sample-render") == 1
    assert "out/first.mp4" in brief
    assert "out/second.mp4" in brief


@pytest.mark.asyncio
@pytest.mark.parametrize("smart", [False, True], ids=["native", "smart"])
@pytest.mark.parametrize("next_tool", ["tail", "list", "status"])
async def test_report_only_updates_from_background_job_records(tmp_path, smart, next_tool):
    from tools import builtins
    from tools.smart_tools import SmartToolRuntime, smart_tool_spec

    jobs = {
        "render-1": {"job_id": "render-1", "state": "running"},
        "render-2": {"job_id": "render-2", "state": "running"},
    }
    manager = SimpleNamespace(
        get=jobs.get,
        list=lambda *, agent, limit: [jobs["render-1"]],
        tail=lambda *args, **kwargs: '{"state":"completed","job_id":"render-1"}',
    )
    context = {"_kernel": SimpleNamespace(background_job_manager=manager)}
    controller = StageCognitiveController(stage="direct", goal="watch two jobs")
    runtime = SmartToolRuntime(tmp_path, {})

    async def observe(method, args):
        name = f"background_job_{method}"
        output = await getattr(builtins, f"execute_{name}")(args, context)
        if smart:
            outcome, _, _ = runtime.complete(
                tool_name=name, arguments=args, output=output, raw_is_error=False,
                details={}, duration_ms=0, call_id=name, audit_context=context,
            )
            output = outcome.model_output()
        controller.observe(
            tool_name=name, arguments=args, output=output, details={},
            is_error=False, tool_profile=smart_tool_spec(name).profile,
        )

    await observe("status", {"job_id": "render-1"})
    await observe("status", {"job_id": "render-2"})
    assert "jobs still being watched: render-1, render-2" in controller.report_brief()

    if next_tool == "tail":
        await observe("tail", {"job_id": "render-1"})
        assert "jobs still being watched: render-1, render-2" in controller.report_brief()
    else:
        jobs["render-1"]["state"] = "succeeded"
        await observe(next_tool, {})
        assert "jobs still being watched: render-2" in controller.report_brief()
        assert "render-1" not in controller.report_brief()
