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

from types import SimpleNamespace

import pytest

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
):
    return controller.observe(
        tool_name=tool_name,
        arguments={"job": "render-1"},
        output=output,
        details=details or {},
        is_error=False,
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


def test_an_active_external_wait_earns_a_reminder_before_the_boundary() -> None:
    controller = StageCognitiveController(stage="outcome", goal="wait for 8 clips")

    for _ in range(3):
        _observe(controller, details={"status": "running"}, output="sampling")

    # The repeat was a legitimate wait: reminder instead of a boundary.
    assert controller.awaiting_decision is False
    reminder = controller.take_soft_reminder()
    assert "HASHI_COGNITIVE_REMINDER" in reminder
    assert "video_status" in reminder
    assert controller.take_soft_reminder() == ""

    # A repeat past the reminder is no longer merely noisy: the boundary fires.
    _observe(controller, details={"status": "running"}, output="sampling")
    assert controller.awaiting_decision is True


def test_a_non_waiting_tool_cycle_still_reaches_the_boundary_at_once() -> None:
    controller = StageCognitiveController(stage="outcome", goal="finish the render")
    _drive_to_boundary(controller)
    assert controller.take_soft_reminder() == ""
    assert controller.snapshot()["interrupt_count"] == 1


class _Registry:
    """Minimal stand-in for _CognitiveControlToolRegistry in the settle path."""

    def __init__(self, verdicts: list[str], *, final: bool = True) -> None:
        self._verdicts = list(verdicts)
        self._final = final
        self.corrections: list[str] = []

    def note_provider_completion(self) -> str:
        return self._verdicts.pop(0) if self._verdicts else ""

    def correction_instruction(self) -> str:
        self.corrections.append("sent")
        return "HASHI_COGNITIVE_CORRECTION: submit the structured decision."

    def final_response_message(self) -> str:
        return "Plain language report about the paused step."

    @property
    def cognitive_final_response_required(self) -> bool:
        return self._final


class _Backend:
    def __init__(self, texts: list[str]) -> None:
        self._texts = list(texts)
        self.prompts: list[str] = []

    async def generate_response(self, prompt, identity, **kwargs):
        self.prompts.append(prompt)
        text = self._texts.pop(0)
        return SimpleNamespace(
            is_success=True,
            text=text,
            usage={"output_tokens": 1},
            cost_usd=0.0,
            tool_call_count=0,
        )


@pytest.mark.asyncio
async def test_the_stage_replays_once_and_returns_the_controller_report() -> None:
    raw_markup = 'I will check. <tool_call>{"name":"video_status"}</tool_call>'
    backend = _Backend([raw_markup])
    registry = _Registry(["CORRECTION_REQUIRED", "FINAL_RESPONSE_REQUIRED"])
    fake = SimpleNamespace(
        _accumulate_usage=lambda usage: None,
        cost_usd=0.0,
        tool_call_count=0,
    )
    request = SimpleNamespace(
        turn_id="turn-1", attempt=1, stage=SimpleNamespace(value="outcome")
    )

    response, text = await HashiStageProvider._settle_cognitive_completion(
        fake,
        backend=backend,
        stage_prompt="stage prompt",
        generation_kwargs={},
        request=request,
        response=SimpleNamespace(
            is_success=True,
            text=raw_markup,
            usage={},
            cost_usd=0.0,
            tool_call_count=0,
        ),
        registry=registry,
    )

    # Exactly one corrective replay, and it carried the corrective instruction.
    assert len(backend.prompts) == 1
    assert "HASHI_COGNITIVE_CORRECTION" in backend.prompts[0]
    assert backend.prompts[0].startswith("stage prompt")

    # The user-facing text is the controller's report, never the raw markup.
    assert text == "Plain language report about the paused step."
    assert "<tool_call" not in (text or "")
    assert response.is_success is True


@pytest.mark.asyncio
async def test_a_legitimate_finalize_keeps_the_models_own_answer() -> None:
    # Control: once a structured FINALIZE is recorded the model's own reply is
    # the answer, so the settle path must not substitute the report.
    registry = _Registry(["FINALIZE"], final=True)
    fake = SimpleNamespace(_accumulate_usage=lambda usage: None, cost_usd=0.0, tool_call_count=0)
    request = SimpleNamespace(
        turn_id="turn-2", attempt=1, stage=SimpleNamespace(value="outcome")
    )
    response = SimpleNamespace(
        is_success=True, text="the finished answer", usage={}, cost_usd=0.0, tool_call_count=0
    )

    returned, text = await HashiStageProvider._settle_cognitive_completion(
        fake,
        backend=_Backend([]),
        stage_prompt="stage prompt",
        generation_kwargs={},
        request=request,
        response=response,
        registry=registry,
    )

    assert text is None
    assert returned.text == "the finished answer"
