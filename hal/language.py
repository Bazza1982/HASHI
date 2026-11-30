"""Author-owned HAL v0.1 language: deterministic, dependency-free compiler.

This is NOT an active automation executor. No command dispatch, network access,
background worker, event subscription, or runtime effect occurs here.
Author-reserved semantics (else, $stop, alias mapping) fail explicitly rather
than being invented by the implementation.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence
import re

EVENTS = frozenset({
    "#turn_finish", "#turn_error", "#turn_commentary",
    "#system_idle", "#hashideploy_finish", "#reboot_ok",
    # Whiteboard stage-transition feed (Phase 2). Stage names are author data,
    # never compiled-in: only this event token is fixed.
    "#whiteboard_stage",
    # Derived by HAL itself when a card's rework round budget is exhausted and
    # one automatic takeover is still allowed. Never produced by the feed: the
    # card context comes from the transition that spent the last round.
    "#rework_exhausted",
})
# Events whose triggers carry a whiteboard card context. Conditions and prompt
# variables are only meaningful for these.
CONTEXT_EVENTS = frozenset({"#whiteboard_stage", "#rework_exhausted"})
AGENT = r"@[A-Za-z_][A-Za-z0-9_-]*(?:@[A-Za-z_][A-Za-z0-9_-]*)?"
ROLE_TARGET = re.compile(r"^@\{(?P<role>[a-z_]+)\}$")
TARGET = (
    rf"(?:{AGENT}|@\{{[a-z_]+\}}|@idle\(@@[A-Za-z_][A-Za-z0-9_-]*\)"
    rf"|@idle\(\[[^\]]*\]\))"
)
WHEN = re.compile(
    rf"^if\s+(?:(?P<agent>{AGENT})\s+)?(?P<event>\#[a-z_]+)"
    r"(?:\s+where\s+(?P<where>\[[^\]]*\]))?"
    rf"\s+then\s+(?P<action>.+)$",
    re.S,
)
PROMPT = re.compile(rf"^(?P<target>{TARGET})\s+\$prompt\s+\"(?P<body>[^\"]*)\"$", re.S)
COMMAND = re.compile(r"^/[A-Za-z_][A-Za-z0-9_-]*(?:\s+[^\r\n\"]+)?$")
UNBOUND = re.compile(r"@agent_trigger(?![A-Za-z0-9_-])")

# Author-selectable condition keys for ``where [...]``. Stage/scope values are
# compared exactly against the event document, so a whiteboard that adds a new
# stage key needs no HAL change.
CONDITION_KEYS = frozenset({
    "project", "from_stage", "to_stage", "category",
    # Card role fields (Phase 3a). Compared by normalised Agent base name so a
    # hand-typed ``may`` / ``may@HASHI7`` / ``@may@HASHI4`` all agree.
    "implementer", "reviewer", "tester", "actor",
    # Board-wide aggregate (Phase 3b); only the numeric operators below.
    "stage_count",
    # Whether THIS card is already under the one automatic rework takeover.
    # The value is injected by HAL from its own rework ledger, never read from
    # a board field and never taken from an Agent's own claim.
    "escalated",
})
# Aggregate keys compare a number, never a string. Kept separate so
# ``stage_count="4"`` stays an explicit error instead of a silent no-match.
COUNT_CONDITION_KEYS = frozenset({"stage_count"})
COUNT_OPERATORS = {">=": "count_ge", "==": "count_eq", ">": "count_gt"}
# Boolean keys compare true/false, never a string value or a team. Kept apart
# so ``escalated="1"`` / ``escalated in @@lane`` stay explicit errors: a
# condition that silently never matched would look like "the card is not
# escalated" forever.
BOOL_CONDITION_KEYS = frozenset({"escalated"})
BOOL_CONDITION_VALUES = frozenset({"true", "false"})
# Keys whose value only exists in HAL's own card ledger. They are legal on the
# card context events and nothing else, and the compiler names the key in the
# diagnostic instead of only saying "a context event is required".
CARD_LEDGER_CONDITION_KEYS = frozenset({"escalated"})
# Condition keys that name an Agent. Only these are normalised and only these
# may use the ``in @@team`` membership operator.
ROLE_CONDITION_KEYS = frozenset({"implementer", "reviewer", "tester", "actor"})
TEAM = r"@@[A-Za-z_][A-Za-z0-9_-]*"
TEAM_NAME = re.compile(rf"^{TEAM}$")
# ``@idle(@@team)`` routes to the first idle member of a declared team; the
# inline form ``@idle([@a, @b@HASHI4])`` names the candidates directly. Both
# freeze their membership at compile time; only the busy check is live.
IDLE_TEAM_TARGET = re.compile(rf"^@idle\((?P<team>{TEAM})\)$")
IDLE_LIST_TARGET = re.compile(r"^@idle\(\[(?P<inner>[^\]]*)\]\)$")
DEFINE = re.compile(
    rf"^define\s+(?P<name>{TEAM})\s*=\s*\[(?P<inner>[^\]]*)\]$",
    re.S,
)
# Card roles a prompt may be routed to. The value comes from the card itself.
ROLE_TARGETS = frozenset({"implementer", "reviewer", "tester"})
# Prompt variables available on a context event. Names are fixed here; the
# values always come from the event document.
PROMPT_VARS = frozenset({
    "card_id", "work_key", "project", "from_stage", "to_stage", "revision",
    "round", "max_rounds", "implementer", "reviewer", "tester", "pr_url",
    "head_sha", "last_verdict", "test_env", "next_step",
    # Batch aggregate (Phase 3b): the size of this batch and its readable card
    # list, computed from the board at dispatch time.
    "stage_count", "batch_cards",
})
VAR = re.compile(r"\{([a-z_]+)\}")


class HALSyntaxError(ValueError):
    """Explicit parser diagnostic, never an automatic execution fallback."""

    def __init__(self, message: str, *, line: int, column: int):
        super().__init__(f"{message} (line {line}, column {column})")
        self.message = message
        self.line = line
        self.column = column


@dataclass(frozen=True)
class HALAction:
    kind: str  # 'prompt' | 'native_command'
    target: str | None = None
    value: str = ""
    # ``@idle(@@team)``: the team name plus its members frozen at compile time,
    # so a later edit of the script cannot re-route a running execution.
    idle_team: str | None = None
    idle_members: tuple[str, ...] = ()


@dataclass(frozen=True)
class HALCondition:
    """One ``where`` condition: ``key="value"`` or ``role in @@team``.

    Team membership is expanded at compile time, so a frozen execution keeps
    the membership it was created with and matching needs no team lookup.
    """

    key: str
    op: str = "equals"  # 'equals' | 'in'
    value: str = ""
    team: str | None = None
    members: tuple[str, ...] = ()


@dataclass(frozen=True)
class HALRule:
    source_agent: str | None
    event: str
    action: HALAction
    terminator: str
    line: int
    # ``where [...]`` conditions, compared against the event context. Empty for
    # rules that match on the event token alone. Legacy frozen programs store
    # (key, value) pairs; ``conditions_match`` accepts both shapes.
    conditions: tuple[HALCondition, ...] = ()


@dataclass(frozen=True)
class HALProgram:
    # Each tuple is one workflow. Only its first rule is an independent entry.
    workflows: tuple[tuple[HALRule, ...], ...]
    # ``define @@team = [...]`` declarations, in script order.
    teams: tuple[tuple[str, tuple[str, ...]], ...] = ()


@dataclass(frozen=True)
class HALEvent:
    name: str
    # Use canonical @agent@hashi_instance identity, not display names.
    agent_identity: str | None = None
    event_id: str | None = None
    # Event document for context events (whiteboard stage transitions). The
    # condition matcher reads it; non-context events leave it None.
    context: Mapping[str, Any] | None = None


def _split_conditions(inner: str) -> list[str]:
    """Split on commas outside double quotes so a value may contain one."""
    parts: list[str] = []
    current: list[str] = []
    in_string = False
    for char in inner:
        if char == '"':
            in_string = not in_string
        if char == "," and not in_string:
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
    if in_string:
        raise ValueError("unclosed string in where clause")
    parts.append("".join(current))
    return [part for part in (p.strip() for p in parts) if part]


def _where_keys(text: str) -> set[str]:
    """Condition keys named in a ``where`` clause, for DIAGNOSTICS only.

    Reads the bracketed text with the same splitter the parser uses, so a key
    that only appears inside a quoted value is not mistaken for a condition.
    Never used for matching: the parser below still decides legality.
    """
    body = text[1:-1] if text.startswith("[") and text.endswith("]") else text
    try:
        parts = _split_conditions(body)
    except ValueError:
        return set()
    keys: set[str] = set()
    for part in parts:
        found = re.match(r"^(?P<key>[a-z_]+)\s*(?:=|in\b|>=|==|>)", part)
        if found is not None:
            keys.add(found.group("key"))
    return keys


_CONDITION_PAIR = re.compile(r'^(?P<key>[a-z_]+)\s*=\s*"(?P<value>[^"]*)"$')
_CONDITION_IN = re.compile(rf"^(?P<key>[a-z_]+)\s+in\s+(?P<team>{TEAM})$")
# ``stage_count>=4`` / ``==4`` / ``>4``: a positive integer threshold, never a
# string comparison.
_CONDITION_COUNT = re.compile(
    r"^(?P<key>stage_count)\s*(?P<op>>=|==|>)\s*(?P<value>[0-9]+)$"
)
# A boolean key in any OTHER form (bare word, numeric operator, lone key). The
# diagnostic names the key and the only two spellings that exist, so the author
# is told WHICH condition is wrong instead of only that some form is invalid.
_CONDITION_BOOL_MALFORMED = re.compile(
    rf"^(?P<key>{'|'.join(sorted(BOOL_CONDITION_KEYS))})\b"
)


def parse_conditions(
    source: str,
    position: int,
    text: str,
    *,
    teams: Mapping[str, tuple[str, ...]] | None = None,
) -> tuple[HALCondition, ...]:
    """Parse ``[key="value", role in @@team, ...]``; never guess at a near miss."""
    try:
        parts = _split_conditions(text[1:-1])
    except ValueError:
        raise _fail(source, position, "Unclosed string in HAL where clause") from None
    if not parts:
        raise _fail(source, position, "Empty HAL where clause")
    defined = teams or {}
    conditions: list[HALCondition] = []
    for part in parts:
        equality = _CONDITION_PAIR.fullmatch(part)
        membership = None if equality else _CONDITION_IN.fullmatch(part)
        aggregate = None if (equality or membership) else _CONDITION_COUNT.fullmatch(part)
        if equality is None and membership is None and aggregate is None:
            malformed_bool = _CONDITION_BOOL_MALFORMED.match(part)
            if malformed_bool is not None:
                named = malformed_bool.group("key")
                raise _fail(
                    source, position,
                    f'HAL {named} must be {named}="true" or {named}="false"',
                )
            raise _fail(
                source, position,
                'HAL where conditions must be key="value" pairs, '
                "'role in @@team' or 'stage_count>=N' separated by commas",
            )
        match = equality or membership or aggregate
        key = match.group("key")
        if key not in CONDITION_KEYS:
            raise _fail(
                source, position,
                f"Unknown HAL condition key: {key} (allowed: {', '.join(sorted(CONDITION_KEYS))})",
            )
        if aggregate is not None:
            threshold = int(aggregate.group("value"))
            if threshold < 1:
                raise _fail(
                    source, position,
                    "HAL stage_count threshold must be a positive integer (>=1)",
                )
            conditions.append(
                HALCondition(
                    key=key,
                    op=COUNT_OPERATORS[aggregate.group("op")],
                    value=str(threshold),
                )
            )
            continue
        if key in COUNT_CONDITION_KEYS:
            raise _fail(
                source, position,
                f"HAL {key} needs a numeric comparison (>=, ==, >), not a string value or team",
            )
        if key in BOOL_CONDITION_KEYS:
            # One spelling only, so a rule can never read as "no match" because
            # the author wrote 1 / yes / TRUE-ish text.
            if membership is not None:
                raise _fail(
                    source, position,
                    f"HAL {key} is a true/false condition, not an Agent field, "
                    "so 'in @@team' cannot be used with it",
                )
            value = (equality.group("value") if equality is not None else "").strip().casefold()
            if value not in BOOL_CONDITION_VALUES:
                raise _fail(
                    source, position,
                    f'HAL {key} must be {key}="true" or {key}="false"',
                )
            conditions.append(HALCondition(key=key, op="equals", value=value))
            continue
        if membership is not None:
            if key not in ROLE_CONDITION_KEYS:
                raise _fail(
                    source, position,
                    f"HAL 'in' conditions need an Agent field "
                    f"({', '.join(sorted(ROLE_CONDITION_KEYS))}), not {key}",
                )
            team = membership.group("team")
            if team not in defined:
                known = ", ".join(defined) if defined else "none defined"
                raise _fail(
                    source, position,
                    f"Undefined HAL team: {team} (defined teams: {known})",
                )
            conditions.append(
                HALCondition(key=key, op="in", team=team, members=defined[team])
            )
            continue
        conditions.append(HALCondition(key=key, op="equals", value=equality.group("value")))
    return tuple(conditions)


def parse_team_definitions(
    source: str,
    statements: Sequence[tuple[str, str, int]],
) -> tuple[dict[str, tuple[str, ...]], set[int]]:
    """Collect ``define @@team = [...]`` declarations before any rule compiles.

    Returns the team table plus the indexes of the statements that were
    definitions, so the rule pass can skip them. Duplicates and malformed
    members are named
    explicitly: a silently ignored definition would route work to the wrong Lane.
    """
    teams: dict[str, tuple[str, ...]] = {}
    definitions: set[int] = set()
    for index, (sentence, _terminator, position) in enumerate(statements):
        if not sentence.lower().startswith("define"):
            continue
        # ``position`` is the raw slice start, which may sit on the previous
        # line's newline; report the definition's own line and column.
        position += len(source[position:]) - len(source[position:].lstrip())
        match = DEFINE.fullmatch(sentence)
        if match is None:
            raise _fail(
                source, position,
                "HAL team definition must read 'define @@name = [@agent, @agent@instance]'",
            )
        name = match.group("name")
        if name in teams:
            raise _fail(source, position, f"HAL team already defined: {name}")
        teams[name] = parse_agent_members(
            source, position, match.group("inner"), label=f"HAL team {name}"
        )
        definitions.add(index)
    return teams, definitions


def parse_agent_members(
    source: str, position: int, inner: str, *, label: str
) -> tuple[str, ...]:
    """Validate one comma-separated member list into frozen Agent identities.

    Shared by ``define @@team = [...]`` and the inline ``@idle([...])`` form so
    both accept exactly the same members and reject the same typos.
    """
    members: list[str] = []
    for member in (part.strip() for part in inner.split(",")):
        if not member:
            raise _fail(
                source, position,
                f"{label} must list Agent identities such as @may@HASHI4",
            )
        if not re.fullmatch(AGENT, member):
            raise _fail(
                source, position,
                f"Invalid HAL team member in {label}: {member} "
                "(expected @agent or @agent@instance)",
            )
        if member not in members:
            members.append(member)
    if not members:
        raise _fail(source, position, f"{label} needs at least one member")
    return tuple(members)


def _fail(source: str, position: int, message: str) -> HALSyntaxError:
    before = source[:position]
    return HALSyntaxError(
        message,
        line=before.count("\n") + 1,
        column=len(before.rsplit("\n", 1)[-1]) + 1,
    )


def _statements(source: str):
    """Scan terminators outside quotes. A semicolon inside a prompt is text."""
    if not isinstance(source, str):
        raise TypeError("HAL script must be a string")
    start = 0
    in_string = False
    for offset, char in enumerate(source):
        if char == '"':
            in_string = not in_string
        if not in_string and char in (";", "."):
            sentence = source[start:offset].strip()
            if not sentence:
                raise _fail(source, start, "Empty HAL rule")
            yield sentence, char, start
            start = offset + 1
    if in_string:
        raise _fail(source, start, "Unclosed HAL string")
    if source[start:].strip():
        raise _fail(source, start, "HAL rule must end with '.' or ';'")
    if not source.strip():
        raise _fail(source, 0, "HAL script is empty")


def compile_hal(source: str) -> HALProgram:
    """Validate the author-defined subset, compile immutable workflow stages.

    Unsupported semantics are intentional errors (never 'parse as no-op').
    """
    statements = list(_statements(source))
    teams, definitions = parse_team_definitions(source, statements)
    chains: list[tuple[HALRule, ...]] = []
    chain: list[HALRule] = []
    for index, (sentence, terminator, position) in enumerate(statements):
        if index in definitions:
            continue
        match = WHEN.fullmatch(sentence)
        if not match:
            raise _fail(source, position, "Expected 'if [@agent] #event then action'")
        source_agent = match.group("agent")
        event = match.group("event")
        if event not in EVENTS:
            raise _fail(source, position, f"Unknown HAL event: {event}")
        if source_agent == "@agent_trigger":
            raise _fail(source, position, "@agent_trigger is a runtime binding, not a source wildcard")
        if source_agent == "@agent_any" and event in {"#system_idle", "#hashideploy_finish", "#reboot_ok"}:
            raise _fail(source, position, "System events have no Agent wildcard source")
        where = match.group("where")
        if where is not None and event not in CONTEXT_EVENTS:
            # A card-ledger key is named explicitly: "a context event is
            # required" is true but does not tell the author WHY their new
            # condition can never work on this event.
            ledger_only = sorted(_where_keys(where) & CARD_LEDGER_CONDITION_KEYS)
            if ledger_only:
                raise _fail(
                    source, position,
                    f"HAL condition {ledger_only[0]} describes the CARD (HAL's own "
                    f"rework ledger), so it only works on a card context event "
                    f"({', '.join(sorted(CONTEXT_EVENTS))}); {event} carries no card",
                )
            raise _fail(
                source, position,
                f"HAL where conditions require a context event ({', '.join(sorted(CONTEXT_EVENTS))})",
            )
        if event in CONTEXT_EVENTS and source_agent is not None:
            raise _fail(
                source, position,
                f"{event} is not an Agent event; declare no source Agent and route in the action",
            )
        conditions = (
            parse_conditions(
                source, position + match.start("where"), where, teams=teams
            )
            if where is not None else ()
        )
        # A dependent stage of a whiteboard workflow still renders the card
        # frozen at its entry, so role targets and variables are legal there
        # even though the stage itself waits for an Agent event.
        entry_event = chain[0].event if chain else event
        card_context = entry_event in CONTEXT_EVENTS
        action_text = match.group("action").strip()
        # The author has not defined the else failure condition or $stop target.
        if re.search(r"\s+else\s+", re.sub(r'"[^"]*"', '""', action_text)):
            raise _fail(source, position, "HAL 'else' semantics are reserved for author approval")
        prompt = PROMPT.fullmatch(action_text)
        if prompt:
            target = prompt.group("target")
            if target == "@agent_any":
                raise _fail(source, position, "@agent_any cannot be a prompt destination")
            role = ROLE_TARGET.fullmatch(target)
            if role is not None:
                if role.group("role") not in ROLE_TARGETS:
                    raise _fail(
                        source, position,
                        f"Unknown HAL role target: {target} "
                        f"(allowed: {', '.join(sorted(ROLE_TARGETS))})",
                    )
                if not card_context:
                    raise _fail(
                        source, position,
                        f"role target {target} needs a card context entry "
                        f"({', '.join(sorted(CONTEXT_EVENTS))})",
                    )
            idle = IDLE_TEAM_TARGET.fullmatch(target)
            idle_list = IDLE_LIST_TARGET.fullmatch(target)
            body = prompt.group("body")
            if card_context:
                unknown = sorted({name for name in VAR.findall(body) if name not in PROMPT_VARS})
                if unknown:
                    raise _fail(
                        source, position,
                        f"Unknown HAL prompt variable(s): {', '.join(unknown)}",
                    )
            if idle is not None:
                team = idle.group("team")
                if team not in teams:
                    known = ", ".join(teams) if teams else "none defined"
                    raise _fail(
                        source, position,
                        f"Undefined HAL team: {team} (defined teams: {known})",
                    )
                members = tuple(teams[team])
                if not members:
                    raise _fail(source, position, f"Team {team} has no members to route to")
                action = HALAction(
                    "prompt", target, body, idle_team=team, idle_members=members
                )
            elif idle_list is not None:
                action_offset = source.find(action_text, position)
                members = parse_agent_members(
                    source,
                    action_offset if action_offset >= 0 else position,
                    idle_list.group("inner"),
                    label="@idle inline list",
                )
                action = HALAction(
                    "prompt", target, body, idle_team=None, idle_members=members
                )
            else:
                action = HALAction("prompt", target, body)
        elif action_text.startswith("/"):
            if not COMMAND.fullmatch(action_text):
                raise _fail(source, position, "Invalid native HASHI command syntax")
            action = HALAction("native_command", None, action_text)
        elif "$stop" in action_text:
            raise _fail(source, position, "$stop target/semantics await author approval")
        else:
            raise _fail(source, position, "Unknown HAL action or invalid prompt syntax")
        line = source[:position].count("\n") + 1
        chain.append(HALRule(source_agent, event, action, terminator, line, conditions))
        if terminator == ".":
            chains.append(tuple(chain))
            chain = []
    if chain:
        raise _fail(source, len(source), "Trailing ';' requires another dependent 'if' rule")
    return HALProgram(tuple(chains), tuple(teams.items()))


def entry_matches(
    rule: HALRule,
    event: HALEvent,
    *,
    current_instance: str | None = None,
) -> bool:
    """Pure event condition matcher; caller MUST pass an entry-stage rule only.

    No polling, command dispatch, side effects, or chain auto-advancement.
    The event adapter must enforce authenticated instance ownership.
    """
    if rule.event != event.name:
        return False
    if not conditions_match(rule.conditions, event.context):
        return False
    return source_matches(
        rule.source_agent,
        event.agent_identity,
        current_instance=current_instance,
    )


def agent_base_name(value: Any) -> str:
    """Normalised Agent name: no leading ``@``, no ``@instance`` suffix, folded.

    Cards are often hand-edited, so ``may``, ``@may@HASHI4`` and a stray
    ``may@HASHI7`` must all name the same Agent. An empty value never matches.
    """
    text = str(value or "").strip()
    if text.startswith("@"):
        text = text[1:]
    return text.split("@", 1)[0].strip().casefold()


def _as_conditions(conditions: Sequence[Any]) -> tuple[HALCondition, ...]:
    """Accept compiled conditions and the legacy (key, value) frozen shape."""
    resolved: list[HALCondition] = []
    for item in conditions or ():
        if isinstance(item, HALCondition):
            resolved.append(item)
            continue
        pair = tuple(item)
        if len(pair) == 2:
            resolved.append(HALCondition(key=str(pair[0]), op="equals", value=str(pair[1])))
            continue
        team = str(pair[2]) if len(pair) > 2 and pair[2] else None
        members = tuple(str(member) for member in pair[3]) if len(pair) > 3 else ()
        resolved.append(
            HALCondition(key=str(pair[0]), op=str(pair[1]), team=team, members=members)
        )
    return tuple(resolved)


def role_condition_matches(condition: HALCondition, actual: Any) -> bool:
    """Compare one Agent field by normalised base name; empty never matches."""
    base = agent_base_name(actual)
    if not base:
        return False
    if condition.op == "in":
        return any(
            agent_base_name(member) == base for member in condition.members
        )
    expected = agent_base_name(condition.value)
    return bool(expected) and base == expected


def condition_as_bool(value: Any) -> bool | None:
    """Read one boolean card-state value; ``None`` means "could not tell".

    HAL injects a real ``bool`` from its own ledger; ``true``/``false`` text is
    accepted as well, so a context that was serialized on the way through an
    event document still resolves. Anything else is unknown, never ``False``.
    """
    if isinstance(value, bool):
        return value
    text = str(value if value is not None else "").strip().casefold()
    if text == "true":
        return True
    if text == "false":
        return False
    return None


def conditions_match(
    conditions: Sequence[Any],
    context: Mapping[str, Any] | None,
) -> bool:
    """Compare ``where`` conditions against the event document (AND semantics).

    Stage/scope keys stay exact and case-sensitive. Agent fields compare by
    normalised base name, so a hand-typed instance suffix cannot silence a Lane.
    A declared condition whose key the event does not carry never matches, so a
    typo or an absent field cannot silently widen the rule.
    """
    if not conditions:
        return True
    if context is None:
        return False
    for condition in _as_conditions(conditions):
        if condition.key not in context:
            return False
        actual = context.get(condition.key)
        if condition.key in BOOL_CONDITION_KEYS:
            # A tri-state read: true, false, or unknown. Only a value HAL could
            # actually resolve may match, so a missing or garbled ledger answer
            # never turns into "not escalated" and never widens the rule.
            if condition.op != "equals":
                return False
            resolved = condition_as_bool(actual)
            if resolved is None or resolved is not (condition.value == "true"):
                return False
            continue
        if isinstance(actual, bool) or actual is None:
            return False
        if condition.key in COUNT_CONDITION_KEYS:
            if condition.op not in {"count_ge", "count_gt", "count_eq"}:
                return False
            try:
                counted = int(actual)
                threshold = int(condition.value or 0)
            except (TypeError, ValueError):
                return False
            if condition.op == "count_ge":
                ok = counted >= threshold
            elif condition.op == "count_gt":
                ok = counted > threshold
            else:
                ok = counted == threshold
            if not ok:
                return False
            continue
        if condition.key in ROLE_CONDITION_KEYS:
            if not role_condition_matches(condition, actual):
                return False
            continue
        if condition.op != "equals":
            return False
        if str(actual) != condition.value:
            return False
    return True


def source_matches(
    source: str | None,
    identity: str | None,
    *,
    current_instance: str | None = None,
) -> bool:
    """Match a declared HAL source against a canonical @name@instance identity.

    - Bare ``@name`` matches only the same-name Agent on ``current_instance``
      (never a remote instance's same-name Agent).
    - Qualified ``@name@instance`` matches that exact Agent and instance.
    - ``@agent_any`` matches any non-empty Agent identity.
    """
    if source is None:
        return True
    if not identity:
        return False
    source = source.casefold()
    if source == "@agent_any":
        return True
    identity = identity.casefold()
    if "@" not in source[1:]:
        local = str(current_instance or "").strip().casefold()
        if local:
            return identity == f"{source}@{local}"
        return source == identity
    return source == identity


def render_context_value(value: Any) -> str:
    """One event field as prompt text; structured values stay compact JSON."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        return ", ".join(render_context_value(item) for item in value)
    if isinstance(value, Mapping):
        return ", ".join(f"{key}={render_context_value(item)}" for key, item in value.items())
    return str(value)


def resolve_role_target(action: HALAction, *, context: Mapping[str, Any] | None) -> str | None:
    """Expand ``@{reviewer}``-style targets from the card's own role field.

    Returns the resolved ``@name`` / ``@name@instance`` spec, or ``None`` when
    no role target is present. An empty role is a hard failure at the caller:
    guessing a reviewer would route work to the wrong Agent.
    """
    if action.kind != "prompt" or not action.target:
        return None
    match = ROLE_TARGET.fullmatch(action.target)
    if match is None:
        return None
    role = match.group("role")
    raw = (context or {}).get(role)
    value = render_context_value(raw).strip()
    if not value:
        return ""
    return value if value.startswith("@") else f"@{value}"


def resolve_prompt(
    action: HALAction,
    *,
    agent_trigger: str | None,
    context: Mapping[str, Any] | None = None,
) -> str:
    """Replace only the author's defined variables in prompt strings.

    ``{variable}`` substitution happens only when a card context is supplied;
    without one the braces are ordinary text (v0.1 rules keep their meaning).
    """
    if action.kind != "prompt":
        raise ValueError("Cannot render a non-prompt action")
    if UNBOUND.search(action.value) and not agent_trigger:
        raise ValueError("@agent_trigger has no Agent for this system event")
    body = UNBOUND.sub(lambda _m: agent_trigger or "", action.value)
    if context is None:
        return body

    def _substitute(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in PROMPT_VARS:
            return match.group(0)
        return render_context_value(context.get(name))

    return VAR.sub(_substitute, body)
# HASHI-Fingerprint: hfp_978ce8347b004c8eb18a1d80b4f6d29d
