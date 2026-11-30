"""HERV3 progress commentary: useful news only, in the conversation language.

These tests pin the four commentary modes at the runtime and presentation
boundaries. HASHI must never author user-visible narration of its own: a Tool
starting, a Tool still running and elapsed time stay in run status, and the
model/packager prompts must demand a concrete finding in the user's language.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import pytest

from adapters.her_v2_provider import effective_commentary_mode
from adapters.stream_events import (
    DELIVERY_USER_COMMENTARY,
    KIND_COMMENTARY,
    StreamEvent,
)
from orchestrator.her_message_router import HERMessageRouter
from orchestrator.her_v2.commentary import (
    NeutralCommentary,
    NullCommentaryPort,
    PackagedCommentary,
    PersonaCommentaryPipeline,
    is_status_only_commentary,
)
from orchestrator.her_v2.config import HERv2Config
from orchestrator.her_v2.interfaces import RecordingDelivery
from orchestrator.her_v2.models import Stage
from orchestrator.her_v2.prompt_catalog import load_prompt_asset
from orchestrator.her_v2.prompts import (
    commentary_prompt_instruction,
    render_direct_system_prompt,
    render_execution_system_prompt,
)
from orchestrator.her_v2 import turn_services
from orchestrator.her_v2.turn_services import TurnServices

MODES = ("off", "raw", "original", "packaged")


class _Packager:
    """Records each packaging request and marks the result as polished."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def package(self, commentary: NeutralCommentary) -> PackagedCommentary:
        self.calls.append(commentary.text)
        return PackagedCommentary(
            source_event_id=commentary.event_id,
            stage=commentary.stage,
            text=f"polished: {commentary.text}",
            provenance="test_packager",
        )


def _commentary(event_id: str, text: str) -> NeutralCommentary:
    return NeutralCommentary(
        event_id=event_id,
        turn_id="turn-progress",
        stage=Stage.DIRECT,
        attempt=1,
        text=text,
    )


def _router(*, commentary_enabled: bool, presented: list[StreamEvent]) -> HERMessageRouter:
    async def presenter(event: StreamEvent) -> bool:
        presented.append(event)
        return True

    return HERMessageRouter(
        request_id="request-progress",
        logger=logging.getLogger("test.herv3.commentary"),
        commentary_presenter=presenter,
        commentary_enabled=lambda: commentary_enabled,
    )


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.mark.asyncio
async def test_a_tool_start_never_authors_a_user_visible_acknowledgement():
    """The removed "Work has started" bubble must not come back."""

    packager = _Packager()
    delivery = RecordingDelivery()
    clock = _Clock()
    services = TurnServices(
        turn_id="turn-no-start-ack",
        downstream=PersonaCommentaryPipeline(packager=packager, delivery=delivery),
        clock=clock,
    )

    services.tool_started("shell", {"command": "dir"}, "call-1")
    # Let any deferred delivery task run before the observation is taken.
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    clock.now += 600.0
    await services.close()

    assert packager.calls == []
    assert delivery.records == []
    assert services.snapshot()["recent_events"][0]["kind"] == "tool_started"


def test_turn_services_holds_no_hardcoded_user_facing_narration():
    """Start-of-work and "still running" text must never live in the runtime."""

    source = Path(turn_services.__file__).read_text(encoding="utf-8")

    assert "Work has started" not in source
    assert "is still running." not in source
    assert "liveness_delivery" not in source


@pytest.mark.asyncio
async def test_a_long_running_tool_stays_in_run_status_and_not_in_the_chat():
    """Liveness survives as Tool age in the snapshot, not as a sent message."""

    packager = _Packager()
    delivery = RecordingDelivery()
    clock = _Clock()
    services = TurnServices(
        turn_id="turn-long-tool",
        downstream=PersonaCommentaryPipeline(packager=packager, delivery=delivery),
        clock=clock,
    )

    services.tool_started("shell", {"command": "dir"}, "call-long")
    clock.now += 900.0
    snapshot = services.snapshot()

    assert delivery.records == []
    assert packager.calls == []
    assert [entry["age_s"] for entry in snapshot["active_tools"]] == [900.0]
    await services.close()


@pytest.mark.asyncio
async def test_commentary_is_silent_when_the_mode_is_off():
    """Off means no pipeline, so a published update cannot reach the user."""

    port = NullCommentaryPort()
    accepted = await port.publish(_commentary("turn:off:1", "Found the cause."))

    assert accepted is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_text"),
    [
        ("raw", "Found the duplicated handler in the checkout flow."),
        ("original", "Found the duplicated handler in the checkout flow."),
    ],
)
async def test_raw_and_original_deliver_the_model_text_unchanged(mode, expected_text):
    """Both stage-authored modes must never re-package (or translate) the text."""

    packager = _Packager()
    delivery = RecordingDelivery()
    pipeline = PersonaCommentaryPipeline(
        packager=packager,
        delivery=delivery,
        stage_authored_persona_stages=frozenset({Stage.DIRECT}),
    )

    assert await pipeline.publish(_commentary(f"turn:{mode}:1", expected_text)) is True
    assert packager.calls == []
    assert [record.text for record in delivery.records] == [expected_text]


@pytest.mark.asyncio
async def test_packaged_applies_the_persona_exactly_once():
    packager = _Packager()
    delivery = RecordingDelivery()
    pipeline = PersonaCommentaryPipeline(
        packager=packager,
        delivery=delivery,
        stage_authored_persona_stages=frozenset(),
    )

    assert await pipeline.publish(_commentary("turn:packaged:1", "Found the cause."))
    assert packager.calls == ["Found the cause."]
    assert [record.text for record in delivery.records] == ["polished: Found the cause."]


@pytest.mark.asyncio
async def test_the_router_presents_user_commentary_only_when_the_mode_allows_it():
    """Telegram and Workbench share this gate, so ``off`` is silent everywhere."""

    quiet: list[StreamEvent] = []
    event = StreamEvent(
        kind=KIND_COMMENTARY,
        summary="Found the cause.",
        event_id="turn:router:1",
        delivery_class=DELIVERY_USER_COMMENTARY,
        origin="her_v2",
        provenance="stage_authored_persona",
    )
    assert await _router(commentary_enabled=False, presented=quiet).route(event) is False
    assert quiet == []

    loud: list[StreamEvent] = []
    assert await _router(commentary_enabled=True, presented=loud).route(event) is True
    assert [item.summary for item in loud] == ["Found the cause."]


def test_every_mode_prompt_demands_the_conversation_language_and_real_news():
    for mode in MODES:
        instruction = commentary_prompt_instruction(mode)
        if mode == "off":
            assert "omit" in instruction
            continue
        assert "language the user is writing in" in instruction
        assert "1-3 sentence" in instruction
        assert "never report that work started" in instruction
        assert "logs" in instruction


def test_rendered_main_prompts_carry_the_same_commentary_rules():
    execution = render_execution_system_prompt(
        goal="Fix the checkout flow",
        relevant_habits=(),
        active_plan=None,
        delegated_execution=None,
        strategy_handoff=None,
        tool_catalogue=(),
        guidance="",
        display_name="Katyusha",
        usable=False,
        commentary_mode="original",
        persona_block_begin="<persona>",
        persona_block_end="</persona>",
    )
    direct = render_direct_system_prompt(
        goal="Fix the checkout flow",
        habit_catalogue=(),
        skills_catalogue=(),
        tool_catalogue=(),
        guidance="",
        display_name="Katyusha",
        usable=False,
        commentary_mode="packaged",
        persona_block_begin="<persona>",
        persona_block_end="</persona>",
    )
    for prompt in (execution, direct):
        assert "language the user is using in this conversation" in prompt
        assert "A Tool starting" in prompt
        assert "Never include raw logs" in prompt


def test_the_persona_polish_prompt_preserves_language_and_forbids_filler():
    asset = load_prompt_asset("system_persona_commentary")

    assert "same language as the original message" in asset
    assert "1-3 sentences" in asset
    assert "generic reassurance" in asset


def test_a_local_only_profile_discloses_its_downgrade_without_losing_the_choice():
    """The saved Persona mode degrades to raw for PCM-only models and is kept."""

    config = HERv2Config.from_mapping(
        {"main": {"provider": "ollama-api", "model": "local-model"}}
    )
    profile = config.profile_for(Stage.DIRECT)

    assert effective_commentary_mode("packaged", profile) == "raw"
    assert effective_commentary_mode("original", profile) == "raw"
    assert effective_commentary_mode("raw", profile) == "raw"


class _FixedPackager:
    """Returns a caller-chosen packaged text, as a Persona pass would."""

    def __init__(self, packaged_text: str) -> None:
        self.packaged_text = packaged_text
        self.calls: list[str] = []

    async def package(self, commentary: NeutralCommentary) -> PackagedCommentary:
        self.calls.append(commentary.text)
        return PackagedCommentary(
            source_event_id=commentary.event_id,
            stage=commentary.stage,
            text=self.packaged_text,
            provenance="test_packager",
        )


@pytest.mark.parametrize(
    "text",
    [
        # The live samples the reviewer reproduced on the test Agents, plus the
        # start note the same Agent wrote again at HEAD 52a095c3.
        "第一步启动。",
        "第一步开始，约需 80 秒。",
        "第一步完成。",
        "实际执行三步。第一步：",
        "先读文件，同时跑第一步。",
        "shell 还在跑。",
        "预计还要 3 分钟。",
        # Round 4 review, negative example: the object of the announced action
        # ("测试") is not news, so this fixes nothing and only occupies the
        # interval the following real result needs.
        "现在开始运行测试。",
        "已经在运行测试。",
        "目前正在核对服务。",
        "下一步，我会检查日志。",
        # English equivalents, including the removed runtime wording.
        "Work has started.",
        "shell is still running.",
        "Currently working on the service check.",
        "Next, I'll check the logs.",
        "Starting step 2, about 40 seconds.",
    ],
)
def test_start_of_work_and_estimated_duration_text_is_status_only(text):
    assert is_status_only_commentary(text) is True


@pytest.mark.parametrize(
    "text",
    [
        # The other live samples, which do carry a result.
        "第一步完成，输出 STEP1。第二步：",
        "确认 build_marker = 5523，STEP1 有回执。接着执行第二步。",
        "第一步完成，输出 STEP1，接着跑第二步。",
        "第二步返回 STEP2。第三步开始。",
        "第一步有了回执：STEP1。继续第二步。",
        # Round 4 review, positive example: a completed, verifiable external
        # result.  The perfective 已 makes this news, not a start note, even
        # though the verb is the same one a start note uses.
        "修复后的服务已启动。",
        "服务已恢复，端口 8080 正常。",
        "无法读取 missing-config.yaml：文件不存在。",
        "测试全部通过。",
        "Found the cause of the failure.",
        "The build is complete but 3 tests fail.",
        "接下来一段是日志摘要。",
        "下一步依赖维护窗口。",
        "接下来检查日志，服务状态正常。",
        "Next is the service status.",
        "Next I will check the logs. The service is healthy.",
    ],
)
def test_a_message_with_a_result_or_blocker_is_never_treated_as_status(text):
    assert is_status_only_commentary(text) is False


@pytest.mark.asyncio
async def test_status_chatter_never_consumes_the_interval_reserved_for_real_news():
    """The reviewer's scenario: start note first, verified result 80s later."""

    packager = _Packager()
    delivery = RecordingDelivery()
    clock = _Clock()
    services = TurnServices(
        turn_id="turn-status-then-news",
        downstream=PersonaCommentaryPipeline(packager=packager, delivery=delivery),
        clock=clock,
    )

    assert await services.publish(_commentary("turn:start:1", "第一步启动。")) is False
    clock.now += 80.0
    assert (
        await services.publish(
            _commentary("turn:news:1", "第一步完成，输出 STEP1，接着跑第二步。")
        )
        is True
    )
    await services.close()

    # The finding arrives immediately: nothing was queued behind a start note.
    assert [record.text for record in delivery.records] == [
        "polished: 第一步完成，输出 STEP1，接着跑第二步。"
    ]
    assert packager.calls == ["第一步完成，输出 STEP1，接着跑第二步。"]


def test_the_round_4_review_pair_is_separated_by_aspect_not_by_subject():
    """正反例: 启动 announces work, but the perfective 已启动 reports a result."""

    assert is_status_only_commentary("现在开始运行测试。") is True
    assert is_status_only_commentary("修复后的服务已启动。") is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("announcement", "finding"),
    [
        ("现在开始运行测试。", "测试全部通过。"),
        ("接下来检查日志。", "目前服务正常。"),
        ("Next I will check the logs.", "The service is now healthy."),
    ],
)
@pytest.mark.parametrize("stage_authored", [True, False])
async def test_a_refused_announcement_does_not_defer_the_following_result(
    announcement, finding, stage_authored
):
    delivery = RecordingDelivery()
    clock = _Clock()
    authored_stages = frozenset({Stage.DIRECT}) if stage_authored else frozenset()
    services = TurnServices(
        turn_id="turn-announce-then-result",
        downstream=PersonaCommentaryPipeline(
            packager=_Packager(),
            delivery=delivery,
            stage_authored_persona_stages=authored_stages,
        ),
        clock=clock,
    )

    accepted = await services.publish(_commentary("turn:announce:1", announcement))
    clock.now += 80.0
    result_delivered = await services.publish(_commentary("turn:result:1", finding))
    clock.now += 20.0
    await services.close()

    expected = finding if stage_authored else f"polished: {finding}"
    assert [record.text for record in delivery.records] == [expected]
    assert accepted is False
    assert result_delivered is True
    assert services.snapshot()["refused_status_only_commentary"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "finding",
    ["修复后的服务已启动。", "目前服务正常。", "The service is now healthy."],
)
@pytest.mark.parametrize("stage_authored", [True, False])
async def test_a_service_finding_reaches_the_user_immediately(finding, stage_authored):
    delivery = RecordingDelivery()
    authored_stages = frozenset({Stage.DIRECT}) if stage_authored else frozenset()
    services = TurnServices(
        turn_id="turn-service-finding",
        downstream=PersonaCommentaryPipeline(
            packager=_Packager(),
            delivery=delivery,
            stage_authored_persona_stages=authored_stages,
        ),
        clock=_Clock(),
    )

    assert await services.publish(_commentary("turn:service:1", finding)) is True
    await services.close()

    expected = finding if stage_authored else f"polished: {finding}"
    assert [record.text for record in delivery.records] == [expected]
    assert services.snapshot()["refused_status_only_commentary"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "polished_text",
    ["第一步开始，约需 80 秒。", "接下来检查日志。", "Next I will check the logs."],
)
async def test_persona_polish_cannot_leak_a_start_or_duration_note(polished_text):
    """A polished message that only announces work must not reach the user."""

    packager = _FixedPackager(polished_text)
    delivery = RecordingDelivery()
    pipeline = PersonaCommentaryPipeline(
        packager=packager,
        delivery=delivery,
        stage_authored_persona_stages=frozenset(),
    )

    assert await pipeline.publish(_commentary("turn:polish-start:1", "读取配置中。")) is False
    assert packager.calls == ["读取配置中。"]
    assert delivery.records == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "polished_text",
    ["polished: 找到重复的 handler 了。", "目前服务正常。", "The service is now healthy."],
)
async def test_persona_polish_still_delivers_a_real_finding(polished_text):
    packager = _FixedPackager(polished_text)
    delivery = RecordingDelivery()
    pipeline = PersonaCommentaryPipeline(
        packager=packager,
        delivery=delivery,
        stage_authored_persona_stages=frozenset(),
    )

    assert (
        await pipeline.publish(
            _commentary("turn:polish-news:1", "找到重复的 handler 了。")
        )
        is True
    )
    assert [record.text for record in delivery.records] == [polished_text]


@pytest.mark.asyncio
async def test_a_refused_status_note_is_counted_for_diagnostics():
    """The snapshot shows that a note was refused, not that the model was mute."""

    delivery = RecordingDelivery()
    services = TurnServices(
        turn_id="turn-refused-count",
        downstream=PersonaCommentaryPipeline(packager=_Packager(), delivery=delivery),
        clock=_Clock(),
    )

    assert await services.publish(_commentary("turn:refused:1", "先读文件，同时跑第一步。")) is False
    assert await services.publish(_commentary("turn:refused:2", "第一步开始，约需 80 秒。")) is False

    assert services.snapshot()["refused_status_only_commentary"] == 2
    assert delivery.records == []
    await services.close()
