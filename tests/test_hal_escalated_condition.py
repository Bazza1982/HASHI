"""HAL language: the ``escalated`` condition (Plan A escalation routing).

Plan B makes a takeover work by rewriting the card's ``implementer``. If the
rescuer forgets, the card is silently handed back to the original Lane. These
tests pin the Plan A replacement: a condition read from HAL's own rework ledger
that no Agent has to remember to maintain, with every unusable spelling failing
at compile time instead of matching nothing forever.
"""
from __future__ import annotations

import pytest

from hal import HALSyntaxError, compile_hal, validate_script
from hal.language import conditions_match

CARD = "card-1"
ESCALATED = {
    "card_id": CARD,
    "project": "Hashi",
    "to_stage": "changes_requested",
    "implementer": "yun",
    "reviewer": "zelda",
    "escalated": True,
}


def first_conditions(script: str):
    return compile_hal(script).workflows[0][0].conditions


# ------------------------------------------------------------------ compiling


def test_escalated_uses_the_existing_equality_syntax():
    """No new symbols: the key is one more ``key="value"`` in the same list."""
    conditions = first_conditions(
        'if #whiteboard_stage where [to_stage="changes_requested", escalated="true"] '
        'then @mimi@HASHI4 $prompt "card {card_id}".'
    )
    assert [(c.key, c.op, c.value) for c in conditions] == [
        ("to_stage", "equals", "changes_requested"),
        ("escalated", "equals", "true"),
    ]
    # Folded, so a hand-typed TRUE cannot become a rule that never fires.
    assert first_conditions(
        'if #whiteboard_stage where [escalated="TRUE"] then @a $prompt "x".'
    )[0].value == "true"
    assert first_conditions(
        'if #whiteboard_stage where [escalated="False"] then @a $prompt "x".'
    )[0].value == "false"


def test_escalated_sits_beside_a_team_membership():
    conditions = first_conditions(
        "define @@lane3 = [@yun@HASHI4, @zelda@HASHI4]."
        'if #whiteboard_stage where [reviewer in @@lane3, escalated="false"] '
        'then @yun@HASHI4 $prompt "card {card_id}".'
    )
    assert conditions[0].op == "in" and conditions[0].team == "@@lane3"
    assert (conditions[1].key, conditions[1].value) == ("escalated", "false")


def test_escalated_is_legal_on_the_derived_exhaustion_event():
    conditions = first_conditions(
        'if #rework_exhausted where [project="Hashi", escalated="false"] '
        'then @mimi@HASHI4 $prompt "rescue {card_id}".'
    )
    assert conditions[-1].value == "false"


@pytest.mark.parametrize(
    "script",
    [
        'if #whiteboard_stage where [escalated="1"] then /x.',
        'if #whiteboard_stage where [escalated="yes"] then /x.',
        'if #whiteboard_stage where [escalated=yes] then /x.',
        'if #whiteboard_stage where [escalated=""] then /x.',
        'if #whiteboard_stage where [escalated>=1] then /x.',
        'define @@lane = [@a@HASHI4].'
        'if #whiteboard_stage where [escalated in @@lane] then /x.',
    ],
)
def test_unusable_escalated_spellings_fail_by_name(script):
    """A boolean that silently never matched would look like "never escalated"."""
    with pytest.raises(HALSyntaxError) as excinfo:
        compile_hal(script)
    assert "escalated" in excinfo.value.message


@pytest.mark.parametrize("event", ["#turn_finish", "#turn_error", "#reboot_ok"])
def test_a_card_less_event_names_the_key_it_cannot_answer(event):
    """Not "where needs a context event": the diagnostic names ``escalated``."""
    script = f'if {event} where [escalated="true"] then @yun@HASHI4 $prompt "x".'
    with pytest.raises(HALSyntaxError) as excinfo:
        compile_hal(script)
    message = excinfo.value.message
    assert "escalated" in message
    assert "#whiteboard_stage" in message and "#rework_exhausted" in message
    assert event in message


def test_validate_reports_the_condition_and_the_diagnostic():
    """What ``/api/hal/validate`` — and therefore the editor — shows the author."""
    good = validate_script(
        'if #whiteboard_stage where [escalated="true"] then @mimi@HASHI4 $prompt "x".'
    )
    assert good["ok"] is True
    assert good["workflows"][0]["stages"][0]["conditions"] == [
        {"key": "escalated", "op": "equals", "value": "true", "team": None, "members": []},
    ]

    bad = validate_script('if #turn_finish where [escalated="true"] then /x.')
    assert bad["ok"] is False
    assert "escalated" in bad["error"]
    assert bad["line"] == 1 and bad["column"] == 1


# ------------------------------------------------------------------- matching


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, True),
        (False, False),
        ("true", True),
        ("false", False),
        # A ledger answer HAL could not resolve is UNKNOWN, not "not escalated":
        # guessing False would hand a taken-over card back to the old Lane.
        (None, False),
        (0, False),
        (1, False),
        ("maybe", False),
        ("", False),
    ],
)
def test_escalated_matches_only_a_resolved_boolean(value, expected):
    conditions = first_conditions(
        'if #whiteboard_stage where [escalated="true"] then @a $prompt "x".'
    )
    assert conditions_match(conditions, {**ESCALATED, "escalated": value}) is expected


def test_escalated_false_matches_a_resolved_false_and_nothing_else():
    conditions = first_conditions(
        'if #whiteboard_stage where [escalated="false"] then @a $prompt "x".'
    )
    assert conditions_match(conditions, {**ESCALATED, "escalated": False}) is True
    assert conditions_match(conditions, {**ESCALATED, "escalated": True}) is False
    assert conditions_match(conditions, {**ESCALATED, "escalated": None}) is False


def test_a_context_without_the_key_never_matches():
    """Old frozen contexts (and a failed ledger read) carry no key at all."""
    conditions = first_conditions(
        'if #whiteboard_stage where [escalated="false"] then @a $prompt "x".'
    )
    assert conditions_match(conditions, {**ESCALATED, "escalated": None}) is False
    context = {key: value for key, value in ESCALATED.items() if key != "escalated"}
    assert conditions_match(conditions, context) is False
    assert conditions_match(conditions, None) is False


def test_escalated_is_and_composed_with_the_other_conditions():
    conditions = first_conditions(
        'if #whiteboard_stage where [project="Hashi", to_stage="changes_requested", '
        'implementer="yun", escalated="true"] then @mimi@HASHI4 $prompt "x".'
    )
    assert conditions_match(conditions, ESCALATED) is True
    assert conditions_match(conditions, {**ESCALATED, "to_stage": "approved"}) is False
    assert conditions_match(conditions, {**ESCALATED, "escalated": False}) is False
    assert conditions_match(conditions, {**ESCALATED, "implementer": "may"}) is False
# HASHI-Fingerprint: hfp_6412b30a91314c69b56acf4305bf20a0
