"""HAL Phase 3a: ``define @@team`` groups and role-based ``where`` filters.

Real compiler and real matcher only: no network, no board, no runtime loop.
Each test pins one guarantee from the Phase 3a card — team declaration
validation, role equality that survives hand-typed identities, ``in @@team``
membership, and three Lanes that never cross-fire.
"""
from __future__ import annotations

import asyncio

import pytest

from hal import HALEvent, HALSyntaxError, compile_hal, entry_matches
from hal.language import conditions_match
from hal.runtime import program_from_json, program_to_json, validate_script

LANES = """define @@lane1 = [@kqs@HASHI4].
define @@lane2 = [@may@HASHI4, @lin_yueru@HASHI4].
define @@lane3 = [@yun@HASHI4, @zhao_ling@HASHI4].
if #whiteboard_stage where [implementer in @@lane1] then @kqs@HASHI4 $prompt "lane1 build".
if #whiteboard_stage where [implementer in @@lane2, to_stage="in_review"] then @lin_yueru@HASHI4 $prompt "lane2 review".
if #whiteboard_stage where [reviewer in @@lane3, to_stage="changes_requested"] then @yun@HASHI4 $prompt "lane3 rework".
"""


def stage_event(**context: object) -> HALEvent:
    return HALEvent(name="#whiteboard_stage", context=context)


def only_rule(script: str):
    program = compile_hal(script)
    assert len(program.workflows) == 1
    return program, program.workflows[0][0]


def matched_rules(script: str, event: HALEvent) -> list[str]:
    """Prompt bodies of every workflow entry that matches, in script order."""
    program = compile_hal(script)
    return [
        workflow[0].action.value
        for workflow in program.workflows
        if entry_matches(workflow[0], event)
    ]


# --- team declarations -------------------------------------------------------


def test_define_team_compiles_and_is_summarised():
    program, rule = only_rule(
        "define @@lane2 = [@may@HASHI4, @lin_yueru@HASHI4].\n"
        'if #whiteboard_stage where [implementer in @@lane2] then @lin_yueru@HASHI4 $prompt "x".'
    )
    assert program.teams == (("@@lane2", ("@may@HASHI4", "@lin_yueru@HASHI4")),)
    assert rule.conditions[0].key == "implementer"
    assert rule.conditions[0].op == "in"
    assert rule.conditions[0].team == "@@lane2"
    assert rule.conditions[0].members == ("@may@HASHI4", "@lin_yueru@HASHI4")


def test_duplicate_team_definition_is_rejected_at_its_own_line():
    script = (
        "define @@lane2 = [@may@HASHI4].\n"
        "define @@lane2 = [@kqs@HASHI4].\n"
        'if #whiteboard_stage where [implementer in @@lane2] then @may@HASHI4 $prompt "x".'
    )
    with pytest.raises(HALSyntaxError) as excinfo:
        compile_hal(script)
    assert "already defined" in excinfo.value.message
    assert (excinfo.value.line, excinfo.value.column) == (2, 1)


def test_undefined_team_reference_fails_at_compile_time():
    with pytest.raises(HALSyntaxError) as excinfo:
        compile_hal(
            'if #whiteboard_stage where [implementer in @@ghost] then @may@HASHI4 $prompt "x".'
        )
    assert "Undefined HAL team: @@ghost" in excinfo.value.message
    assert excinfo.value.line == 1
    assert excinfo.value.column > 0


@pytest.mark.parametrize(
    ("definition", "expected"),
    [
        ("define @@lane2 = [may@HASHI4].", "Invalid HAL team member"),
        ("define @@lane2 = [].", "must list Agent identities"),
        ("define lane2 = [@may@HASHI4].", "HAL team definition must read"),
    ],
)
def test_malformed_team_definitions_are_named(definition, expected):
    with pytest.raises(HALSyntaxError) as excinfo:
        compile_hal(definition + '\nif #system_idle then /help;')
    assert expected in excinfo.value.message


def test_in_requires_a_role_field():
    with pytest.raises(HALSyntaxError) as excinfo:
        compile_hal(
            "define @@lane2 = [@may@HASHI4].\n"
            'if #whiteboard_stage where [project in @@lane2] then @may@HASHI4 $prompt "x".'
        )
    assert "need an Agent field" in excinfo.value.message


# --- role equality with hand-typed identities --------------------------------


@pytest.mark.parametrize(
    "written", ["may", "@may@HASHI4", "may@HASHI7", "MAY", "@May@HASHI4"]
)
def test_implementer_equality_survives_hand_typing(written):
    _program, rule = only_rule(
        'if #whiteboard_stage where [implementer="may"] then @lin_yueru@HASHI4 $prompt "x".'
    )
    assert entry_matches(rule, stage_event(implementer=written)) is True


@pytest.mark.parametrize(
    "qualified", ["@may@HASHI4", "may@HASHI7", "@MAY@HASHI7"]
)
def test_qualified_implementer_condition_matches_bare_card_value(qualified):
    _program, rule = only_rule(
        f'if #whiteboard_stage where [implementer="{qualified}"] '
        'then @lin_yueru@HASHI4 $prompt "x".'
    )
    assert entry_matches(rule, stage_event(implementer="may")) is True


@pytest.mark.parametrize("written", ["kqs", "kqs@HASHI4", "@mayy@HASHI4", "", None])
def test_role_equality_never_widens_to_another_agent(written):
    _program, rule = only_rule(
        'if #whiteboard_stage where [implementer="may"] then @lin_yueru@HASHI4 $prompt "x".'
    )
    assert entry_matches(rule, stage_event(implementer=written)) is False


def test_missing_role_field_never_matches():
    _program, rule = only_rule(
        'if #whiteboard_stage where [reviewer="lin_yueru"] then @lin_yueru@HASHI4 $prompt "x".'
    )
    assert entry_matches(rule, stage_event(implementer="lin_yueru")) is False


def test_empty_condition_value_never_matches():
    _program, rule = only_rule(
        'if #whiteboard_stage where [tester=""] then @lin_yueru@HASHI4 $prompt "x".'
    )
    assert entry_matches(rule, stage_event(tester="")) is False
    assert entry_matches(rule, stage_event(tester="anyone")) is False


# --- membership --------------------------------------------------------------


@pytest.mark.parametrize(
    "written", ["may", "@may@HASHI4", "may@HASHI7", "  @MAY@HASHI4  "]
)
def test_in_team_membership_matches_hand_typed_implementer(written):
    program = compile_hal(
        "define @@lane2 = [@may@HASHI4, @lin_yueru@HASHI4].\n"
        'if #whiteboard_stage where [implementer in @@lane2] then @lin_yueru@HASHI4 $prompt "x".'
    )
    assert entry_matches(program.workflows[0][0], stage_event(implementer=written)) is True


@pytest.mark.parametrize("written", ["kqs", "@kqs@HASHI4", "", None])
def test_in_team_membership_rejects_non_members(written):
    program = compile_hal(
        "define @@lane2 = [@may@HASHI4, @lin_yueru@HASHI4].\n"
        'if #whiteboard_stage where [implementer in @@lane2] then @lin_yueru@HASHI4 $prompt "x".'
    )
    assert entry_matches(program.workflows[0][0], stage_event(implementer=written)) is False


def test_role_membership_and_stage_conditions_are_and_ed():
    rule_script = (
        "define @@lane2 = [@may@HASHI4, @lin_yueru@HASHI4].\n"
        'if #whiteboard_stage where [implementer in @@lane2, to_stage="in_review"] '
        'then @lin_yueru@HASHI4 $prompt "x".'
    )
    _program, rule = only_rule(rule_script)
    assert entry_matches(rule, stage_event(implementer="may", to_stage="in_review")) is True
    assert entry_matches(rule, stage_event(implementer="may", to_stage="working")) is False
    assert entry_matches(rule, stage_event(implementer="kqs", to_stage="in_review")) is False


# --- three Lane isolation ----------------------------------------------------


def test_three_lanes_route_to_exactly_one_workflow():
    assert matched_rules(LANES, stage_event(implementer="kqs", to_stage="in_review")) == [
        "lane1 build"
    ]
    assert matched_rules(LANES, stage_event(implementer="may", to_stage="in_review")) == [
        "lane2 review"
    ]
    assert matched_rules(LANES, stage_event(implementer="may", to_stage="working")) == []
    assert matched_rules(
        LANES, stage_event(reviewer="zhao_ling@HASHI7", to_stage="changes_requested")
    ) == ["lane3 rework"]


def test_lane_two_events_never_fire_lane_one_or_three():
    """A near-miss identity in one Lane cannot wake a neighbouring Lane."""
    lane2 = stage_event(implementer="lin_yueru@HASHI9", to_stage="in_review")
    assert matched_rules(LANES, lane2) == ["lane2 review"]
    # Same hand-typing pattern in a field the other Lanes do not filter on.
    assert matched_rules(LANES, stage_event(reviewer="kqs", to_stage="in_review")) == []


def test_team_membership_is_frozen_with_the_compiled_program():
    program = compile_hal(
        "define @@lane2 = [@may@HASHI4].\n"
        'if #whiteboard_stage where [implementer in @@lane2] then @may@HASHI4 $prompt "x".'
    )
    restored = program_from_json(program_to_json(program))
    rule = restored.workflows[0][0]
    assert rule.conditions[0].members == ("@may@HASHI4",)
    assert entry_matches(rule, stage_event(implementer="may@HASHI7")) is True


# --- backward compatibility --------------------------------------------------


def test_scripts_without_defines_keep_their_meaning():
    program = compile_hal('if #system_idle then /help.')
    assert program.teams == ()
    assert program.workflows[0][0].conditions == ()


def test_legacy_frozen_pairs_still_match():
    """Executions frozen before Phase 3a stored ``(key, value)`` pairs."""
    blob = [[{
        "source_agent": None,
        "event": "#whiteboard_stage",
        "action_kind": "prompt",
        "action_target": "@lin_yueru@HASHI4",
        "action_value": "x",
        "terminator": ".",
        "line": 1,
        "conditions": [["to_stage", "in_review"]],
    }]]
    rule = program_from_json(blob).workflows[0][0]
    assert entry_matches(rule, stage_event(to_stage="in_review")) is True
    assert entry_matches(rule, stage_event(to_stage="working")) is False


def test_stage_conditions_stay_exact_and_case_sensitive():
    _program, rule = only_rule(
        'if #whiteboard_stage where [to_stage="in_review"] then @lin_yueru@HASHI4 $prompt "x".'
    )
    assert entry_matches(rule, stage_event(to_stage="in_review")) is True
    assert entry_matches(rule, stage_event(to_stage="In_Review")) is False


def test_equality_conditions_keep_the_legacy_frozen_shape():
    program = compile_hal(
        'if #whiteboard_stage where [to_stage="in_review"] then @lin_yueru@HASHI4 $prompt "x".'
    )
    assert program_to_json(program)[0][0]["conditions"] == [["to_stage", "in_review"]]


def test_conditions_match_accepts_both_shapes():
    legacy = [("to_stage", "in_review")]
    assert conditions_match(legacy, {"to_stage": "in_review"}) is True
    assert conditions_match(legacy, {"to_stage": "done"}) is False


# --- validate response -------------------------------------------------------


def test_validate_reports_defined_teams():
    result = validate_script(
        "define @@lane2 = [@may@HASHI4, @lin_yueru@HASHI4].\n"
        'if #whiteboard_stage where [implementer in @@lane2] then @lin_yueru@HASHI4 $prompt "x".'
    )
    assert result["ok"] is True
    assert result["teams"] == [
        {"name": "@@lane2", "members": ["@may@HASHI4", "@lin_yueru@HASHI4"]}
    ]
    condition = result["workflows"][0]["stages"][0]["conditions"][0]
    assert condition["key"] == "implementer"
    assert condition["op"] == "in"
    assert condition["members"] == ["@may@HASHI4", "@lin_yueru@HASHI4"]


def test_validate_endpoint_reports_teams_over_real_http(tmp_path):
    """The real ``/hal/validate`` handler must expose the team summary."""
    from tests.test_hal_service import FakeServer, FakeSessionStore, api_client, make_service

    service, _adapter = make_service(tmp_path, FakeSessionStore())
    server = FakeServer(service)

    async def scenario():
        async with api_client(server) as client:
            response = await client.post(
                "/hal/validate",
                json={
                    "script": (
                        "define @@lane2 = [@may@HASHI4, @lin_yueru@HASHI4].\n"
                        'if #whiteboard_stage where [implementer in @@lane2] '
                        'then @lin_yueru@HASHI4 $prompt "x".'
                    )
                },
            )
            assert response.status == 200
            payload = await response.json()
            assert payload["schema"] == "hashi.hal/v1"
            assert payload["teams"] == [
                {"name": "@@lane2", "members": ["@may@HASHI4", "@lin_yueru@HASHI4"]}
            ]

            response = await client.post(
                "/hal/validate",
                json={"script": "define @@t = [@may@HASHI4].\nif #whiteboard_stage where [reviewer in @@nope] then @may@HASHI4 $prompt \"x\"."},
            )
            assert response.status == 200
            payload = await response.json()
            assert payload["ok"] is False
            assert payload["teams"] == []
            assert payload["line"] == 2
            assert "Undefined HAL team: @@nope" in payload["error"]

    asyncio.run(scenario())


def test_validate_error_carries_position_and_no_teams():
    result = validate_script(
        "define @@lane2 = [@may@HASHI4].\n"
        'if #whiteboard_stage where [implementer in @@ghost] then @may@HASHI4 $prompt "x".'
    )
    assert result["ok"] is False
    assert result["teams"] == []
    assert result["line"] == 2
    assert "Undefined HAL team: @@ghost" in result["error"]
# HASHI-Fingerprint: hfp_f5d7cbe2490f45b2bcfbab29b56582dc
