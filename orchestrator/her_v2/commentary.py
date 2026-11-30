"""HER v2 commentary lane.

Ordinary stage commentary is optional; compulsory Replanning builds its
required event from a successful validated stage result. Strategy and Planning
may author already-Persona-styled progress while later compatibility stages can
still use the isolated Persona packager. This module deliberately knows nothing
about lifecycle events, plans, execution state, provider prompts, Persona files,
or Telegram. Presentation handling and transport are composed outside
:class:`HERv2Runtime`.
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Protocol

from .models import Stage, StageResponse
from .structured import response_data


# Immediate Response already owns a dedicated user-facing lane, and the
# Planning/Replanning/Review/Finalisation stages were retired with the
# multi-stage Harness. Sub-agents are not user-facing. Tool-enabled Direct and
# Execution provider commentary enters this typed lane before transport, while
# Execution also retains exact provisional draft delivery.
COMMENTARY_STAGES = frozenset({Stage.DIRECT, Stage.EXECUTION})


class CommentaryValidationError(ValueError):
    """A commentary field or event is not safe to publish."""


# Interim commentary exists to carry news, so a message that only announces the
# start, the continuation, or the expected duration of work must not reach the
# user at all.  Sending one is worse than silence: it consumes the commentary
# interval, so the first real finding is deferred and then discarded when the
# turn ends.  The filter below strips step scaffolding, start/continuation
# wording and time estimates; a message survives as soon as any factual
# remainder (a result, a finding, a blocker) is left over.
_STATUS_ONLY_ORDINALS = re.compile(
    r"第\s*[0-9０-９〇零一二三四五六七八九十百两]+\s*"
    r"(?:步|阶段|轮|项|部分|环节|个阶段|个任务)?"
    r"|\b(?:step|stage|round|phase)\s*(?:[0-9]+|one|two|three|four|five|six)\b",
    re.IGNORECASE,
)
# Bare step counts ("三步") carry no more news than an ordinal does.
_STATUS_ONLY_COUNTS = re.compile(
    r"[0-9０-９一二三四五六七八九十百两]+\s*(?:步|个步骤|个环节|个阶段|个环节)"
)
_STATUS_ONLY_DURATIONS = re.compile(
    r"(?:approximately|approx|roughly|around|about|eta"
    r"|大约|大概|约需|预计还要|预计还需|预计|估计还要|估计还需|估计"
    r"|需要|耗时|用时|还需|还要|约)?\s*"
    r"[0-9０-９]+(?:\.[0-9]+)?\s*"
    r"(?:毫秒|秒钟|秒|分钟|分|小时|milliseconds?|ms|seconds?|secs?|minutes?|mins?"
    r"|hours?|hrs?|s|m|h)\b",
    re.IGNORECASE,
)
# A whole sentence shaped like "<tool> is still running" or "work has started"
# is status chatter even when the leading word is an identifier the lexicon
# cannot know.  The template is anchored, so any real finding after it keeps
# the message.
_STATUS_ONLY_TEMPLATES = re.compile(
    r"^(?:the\s+)?[\w\u4e00-\u9fff][\w\u4e00-\u9fff .:\\/_-]{0,40}?\s*"
    r"(?:is\s+still\s+running|has\s+started|have\s+started|is\s+(?:now\s+)?(?:running"
    r"|in\s+progress|under\s*way)|(?:has\s+)?just\s+(?:started|begun)|kicked\s+off)"
    r"[\s.!。！~]*$",
    re.IGNORECASE,
)
_STATUS_ONLY_ZH_TEMPLATES = re.compile(
    r"^[\w\u4e00-\u9fff][\w\u4e00-\u9fff .:\\/_-]{0,40}?"
    r"(?:还在|仍在|正在|刚刚开始|已经开始)?(?:跑|运行|执行|处理|启动|开始)(?:中|了|着)?"
    r"[\s.!。！~]*$"
)
_STATUS_ONLY_WORDS = re.compile(
    # Chinese: start, continuation, in-flight and bare progress markers.
    r"已经开始|启动|开始|开工|开跑|开干|着手|动工|动手|进入|继续|接着|随后|然后|接下来"
    r"|现在|目前|正在|已经|准备|即将|马上|立刻|稍后|进一步"
    r"|执行中|运行中|进行中|处理中|跑起来|跑完|跑|走起|完成了|完成|做完"
    r"|执行|运行|处理|操作|进行|实际|逐步|依次|按顺序"
    # Planning-ahead phrasing that names the next action instead of a result.
    r"|同时|一并|顺带|先要|先|读取|读|打开|查看|检查|核查|文件|目录|脚本|命令"
    r"|了|着|中|并|且|都|也|就|要|会|将|是|在|又|再"
    # English: the same status families, longest forms first.
    r"|kicking\s+off|kick\s+off|kicked\s+off|getting\s+started|get\s+started|got\s+started"
    r"|still\s+running|in\s+progress|under\s+way|underway|working\s+on|working\s+through"
    r"|starting|started|starts|start|beginning|begins|began|begin"
    r"|continuing|continues|continued|continue|proceeding|proceeds|proceeded|proceed"
    r"|currently|already|now|next|then|running|runs|run"
    r"|executing|executes|execute|processing|processes|process"
    r"|is|are|was|were|has|have|had|will|would|be|been|being|it|its"
    r"|the|a|an|of|to|for|with|and"
    r"|almost\s+done|nearly\s+(?:done|finished|complete)"
    r"|finishing|finished|finishes|finish|completed|completes|complete|done",
    re.IGNORECASE,
)
# Anything here is news by definition, so the message is kept even when it is
# short, awkwardly worded, or starts with "step one".
_STATUS_ONLY_KEEP_MARKERS = re.compile(
    r"失败|错误|异常|报错|无法|不能|拒绝|阻塞|阻碍|找不到|不存在|缺失|缺少|冲突"
    r"|发现|结果|回执|输出|数值|结论|建议|确认|根因|证据|复现"
    r"|fail|error|blocked|missing|cannot|can't|unable|conflict|found|discovered"
    r"|result|issue|problem|because",
    re.IGNORECASE,
)


def is_status_only_commentary(text: str) -> bool:
    """True when a message only announces work starting, continuing or fitting time.

    Model-authored commentary reaches the user through one typed lane; this is
    the runtime-side gate that keeps start-of-work and estimated-duration
    chatter from occupying the interval reserved for real news.  A message with
    any factual remainder (a value, a finding, a decision, a blocker) is never
    classified as status-only.
    """

    normalized = " ".join(str(text or "").split())
    if not normalized:
        return True
    if _STATUS_ONLY_KEEP_MARKERS.search(normalized):
        return False
    if _STATUS_ONLY_TEMPLATES.match(normalized) or _STATUS_ONLY_ZH_TEMPLATES.match(
        normalized
    ):
        return True
    remainder = _STATUS_ONLY_ORDINALS.sub(" ", normalized)
    remainder = _STATUS_ONLY_COUNTS.sub(" ", remainder)
    remainder = _STATUS_ONLY_DURATIONS.sub(" ", remainder)
    remainder = _STATUS_ONLY_WORDS.sub(" ", remainder)
    leftover = [
        char
        for char in remainder
        if not char.isspace()
        and not char.isdigit()
        and not unicodedata.category(char).startswith(("P", "S", "Z", "C"))
    ]
    return not leftover


@dataclass(frozen=True)
class NeutralCommentary:
    """A message supplied by one successful stage.

    The historical type name remains part of the compatibility boundary. The
    pipeline decides whether a stage already applied the presentation Persona
    or still requires isolated packaging.
    """

    event_id: str
    turn_id: str
    stage: Stage
    attempt: int
    text: str
    required_facts: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        event_id = str(self.event_id or "").strip()
        turn_id = str(self.turn_id or "").strip()
        text = str(self.text or "").strip()
        if not event_id or not turn_id:
            raise CommentaryValidationError(
                "neutral commentary requires event and turn identifiers"
            )
        if self.stage not in COMMENTARY_STAGES:
            raise CommentaryValidationError(
                f"{self.stage.value} is not a user-commentary stage"
            )
        if int(self.attempt) < 1:
            raise CommentaryValidationError(
                "neutral commentary attempt must be positive"
            )
        if not text:
            raise CommentaryValidationError("neutral commentary is empty")
        required_facts = tuple(
            str(item or "").strip() for item in self.required_facts
        )
        if any(not item for item in required_facts):
            raise CommentaryValidationError(
                "neutral commentary required facts must be non-empty"
            )
        object.__setattr__(self, "event_id", event_id)
        object.__setattr__(self, "turn_id", turn_id)
        object.__setattr__(self, "text", text)
        object.__setattr__(self, "required_facts", required_facts)


@dataclass(frozen=True)
class DraftResponseCommentary:
    """Exact provisional Primary Execution text for the commentary lane."""

    event_id: str
    turn_id: str
    response: str

    def __post_init__(self) -> None:
        event_id = str(self.event_id or "").strip()
        turn_id = str(self.turn_id or "").strip()
        response = str(self.response or "").strip()
        if not event_id or not turn_id:
            raise CommentaryValidationError(
                "draft response commentary requires event and turn identifiers"
            )
        if not response:
            raise CommentaryValidationError("draft response commentary is empty")
        object.__setattr__(self, "event_id", event_id)
        object.__setattr__(self, "turn_id", turn_id)
        object.__setattr__(self, "response", response)

    @property
    def text(self) -> str:
        return f"DRAFT RESPONSE\n\n{self.response}"


@dataclass(frozen=True)
class PackagedCommentary:
    """Persona-packaged output accepted by the commentary delivery boundary."""

    source_event_id: str
    stage: Stage
    text: str
    provenance: str
    fallback: bool = False
    error_type: str = ""
    draft_response: bool = False

    def __post_init__(self) -> None:
        source_event_id = str(self.source_event_id or "").strip()
        text = str(self.text or "").strip()
        provenance = str(self.provenance or "").strip()
        if not source_event_id or not provenance:
            raise CommentaryValidationError(
                "packaged commentary requires source identity and provenance"
            )
        if self.stage not in COMMENTARY_STAGES:
            raise CommentaryValidationError(
                f"{self.stage.value} is not a packaged-commentary stage"
            )
        if not text:
            raise CommentaryValidationError("packaged commentary is empty")
        if self.draft_response and (
            self.stage is not Stage.EXECUTION
            or not text.startswith("DRAFT RESPONSE\n\n")
        ):
            raise CommentaryValidationError(
                "draft response commentary must preserve the labelled Execution draft"
            )
        object.__setattr__(self, "source_event_id", source_event_id)
        object.__setattr__(self, "text", text)
        object.__setattr__(self, "provenance", provenance)
        object.__setattr__(self, "error_type", str(self.error_type or ""))


class CommentaryPort(Protocol):
    """Runtime-facing neutral commentary boundary."""

    async def publish(self, commentary: NeutralCommentary) -> bool: ...

    async def publish_draft(self, commentary: DraftResponseCommentary) -> bool: ...


class PersonaPackager(Protocol):
    """Presentation-only boundary: neutral commentary in, packaged prose out."""

    async def package(self, commentary: NeutralCommentary) -> PackagedCommentary: ...


class PackagedCommentaryDelivery(Protocol):
    """Transport boundary that cannot accept an untyped raw string."""

    async def deliver_packaged_commentary(
        self, commentary: PackagedCommentary
    ) -> bool: ...


@dataclass
class NullCommentaryPort:
    async def publish(self, commentary: NeutralCommentary) -> bool:
        del commentary
        return False

    async def publish_draft(self, commentary: DraftResponseCommentary) -> bool:
        del commentary
        return False


@dataclass
class RecordingCommentaryPort:
    records: list[NeutralCommentary] = field(default_factory=list)
    drafts: list[DraftResponseCommentary] = field(default_factory=list)
    fail: bool = False
    accept_drafts: bool = False

    async def publish(self, commentary: NeutralCommentary) -> bool:
        if self.fail:
            raise RuntimeError("recording commentary port failure")
        if all(item.event_id != commentary.event_id for item in self.records):
            self.records.append(commentary)
        return True

    async def publish_draft(self, commentary: DraftResponseCommentary) -> bool:
        if self.fail:
            raise RuntimeError("recording commentary port failure")
        if all(item.event_id != commentary.event_id for item in self.drafts):
            self.drafts.append(commentary)
        return self.accept_drafts


class PersonaCommentaryPipeline:
    """Prepare, then deliver, each logical commentary event at most once.

    Event IDs are reserved before packaging.  A transport ambiguity therefore
    cannot cause replay to duplicate a user-facing message.  Pipeline failure
    remains an optional presentation failure and is returned as ``False``.

    Stages listed in ``stage_authored_persona_stages`` have already applied the
    current PCM Persona under their presentation-only prompt contract. Their
    validated text is delivered directly, avoiding a second model invocation.
    Other stages retain the isolated Persona packager for compatibility and for
    required control-message rendering elsewhere in the runtime.
    """

    def __init__(
        self,
        *,
        packager: PersonaPackager,
        delivery: PackagedCommentaryDelivery,
        stage_authored_persona_stages: frozenset[Stage] | None = None,
    ) -> None:
        self.packager = packager
        self.delivery = delivery
        authored = frozenset(stage_authored_persona_stages or ())
        unsupported = authored - COMMENTARY_STAGES
        if unsupported:
            labels = ", ".join(sorted(stage.value for stage in unsupported))
            raise ValueError(
                "stage-authored Persona commentary has unsupported stages: "
                + labels
            )
        self.stage_authored_persona_stages = authored
        self._lock = asyncio.Lock()
        self._delivery_lock = asyncio.Lock()
        self._attempts: dict[str, asyncio.Task[bool]] = {}
        self._closed = False

    async def publish(self, commentary: NeutralCommentary) -> bool:
        async with self._lock:
            if self._closed:
                return False
            task = self._attempts.get(commentary.event_id)
            if task is None:
                task = asyncio.create_task(self._prepare_then_deliver(commentary))
                self._attempts[commentary.event_id] = task
        return await asyncio.shield(task)

    async def publish_draft(self, commentary: DraftResponseCommentary) -> bool:
        async with self._lock:
            if self._closed:
                return False
            task = self._attempts.get(commentary.event_id)
            if task is None:
                task = asyncio.create_task(self._deliver_draft(commentary))
                self._attempts[commentary.event_id] = task
        return await asyncio.shield(task)

    async def close(self) -> None:
        """Fence new commentary and cancel the real shielded attempts."""

        async with self._lock:
            self._closed = True
            pending = tuple(
                task for task in self._attempts.values() if not task.done()
            )
            for task in pending:
                task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _prepare_then_deliver(self, commentary: NeutralCommentary) -> bool:
        try:
            async with self._delivery_lock:
                if self._closed:
                    return False
                if commentary.stage in self.stage_authored_persona_stages:
                    packaged = PackagedCommentary(
                        source_event_id=commentary.event_id,
                        stage=commentary.stage,
                        text=commentary.text,
                        provenance="stage_authored_persona",
                    )
                else:
                    packaged = await self.packager.package(commentary)
                if packaged.source_event_id != commentary.event_id:
                    raise CommentaryValidationError(
                        "packager changed the source commentary identity"
                    )
                if is_status_only_commentary(packaged.text):
                    # Persona styling must never turn a message into (or leave it
                    # as) a bare start-of-work or estimated-duration note.  Drop
                    # it here as well so nothing can leak past the neutral gate.
                    return False
                if self._closed:
                    return False
                return bool(
                    await self.delivery.deliver_packaged_commentary(packaged)
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

    async def _deliver_draft(self, commentary: DraftResponseCommentary) -> bool:
        try:
            async with self._delivery_lock:
                if self._closed:
                    return False
                packaged = PackagedCommentary(
                    source_event_id=commentary.event_id,
                    stage=Stage.EXECUTION,
                    text=commentary.text,
                    provenance="primary_execution_draft",
                    draft_response=True,
                )
                return bool(
                    await self.delivery.deliver_packaged_commentary(packaged)
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            return False


def commentary_from_stage_response(
    response: StageResponse,
    *,
    turn_id: str,
    stage: Stage,
    invocation: int,
    attempt: int,
) -> NeutralCommentary | None:
    """Extract one optional stage-authored field without affecting validity."""

    if stage not in COMMENTARY_STAGES:
        return None
    data = response_data(response)
    raw = data.get("commentary")
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise CommentaryValidationError("commentary must be a string when present")
    text = raw.strip()
    if not text:
        raise CommentaryValidationError("commentary must be non-empty when present")
    return NeutralCommentary(
        event_id=f"{turn_id}:commentary:{stage.value}:{invocation}:{attempt}",
        turn_id=turn_id,
        stage=stage,
        attempt=attempt,
        text=text,
    )
# HASHI-Fingerprint: hfp_f3f036e3bfbd4249a5c41a6b60dd9055
