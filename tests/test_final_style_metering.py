"""The presentation check is billed against the model that actually ran it."""

from __future__ import annotations

from types import SimpleNamespace

from adapters.her_v2_provider import HashiStageProvider
from tools.meter_cost import (
    PerCallUsageLineItem,
    UsageReceipt,
    format_cost_tail,
)


def _item(phase: str, model: str) -> PerCallUsageLineItem:
    return PerCallUsageLineItem(
        request_id=f"request:{phase}",
        phase=phase,
        engine="deepseek-api",
        model=model,
        input_tokens=1000,
        output_tokens=200,
        token_source="provider",
        cost_usd=0.001,
        cost_source="provider",
    )


def test_rewrite_calls_are_grouped_into_the_style_role_with_their_own_model():
    receipt = UsageReceipt(
        request_id="request",
        parent_request_id="",
        line_items=[
            _item("direct", "deepseek-chat"),
            _item("final_style_rewrite", "deepseek-reasoner"),
        ],
    )

    tail = format_cost_tail(receipt, locale="en")

    style_lines = [line for line in tail.splitlines() if "deepseek-reasoner" in line]
    assert style_lines, tail
    assert "deepseek-chat" in tail
    assert "rewritten" in tail.lower() or "final" in tail.lower()


def test_a_rewrite_decision_is_recorded_against_the_style_call():
    item = _item("final_style", "deepseek-reasoner")
    notifications: list[PerCallUsageLineItem] = []
    stub = SimpleNamespace(
        usage_line_items=[item],
        _notify_usage_observer=notifications.append,
    )

    HashiStageProvider.mark_final_style_decision(
        stub, "request:final_style", "rewrite"
    )

    assert item.phase == "final_style_rewrite"
    assert notifications == [item]


def test_a_keep_decision_is_billed_as_a_check_without_a_rewrite():
    item = _item("final_style", "deepseek-reasoner")
    stub = SimpleNamespace(
        usage_line_items=[item],
        _notify_usage_observer=lambda _item: None,
    )

    HashiStageProvider.mark_final_style_decision(stub, "request:final_style", "keep")

    assert item.phase == "final_style_check"
# HASHI-Fingerprint: hfp_eb9fe1db51f34a4fb69542f2e9437291
