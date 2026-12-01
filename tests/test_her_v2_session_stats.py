"""Focused tests for the derived HERV3 Session statistics projection."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from adapters.openrouter_api import (
    OpenRouterAdapter,
    _APIResult,
    _sent_messages_from_payload,
)
from orchestrator.her_v2.session_store import HerSessionStore, _digest


SESSION_ID = "session-stats-1"
TURN_ID = "turn-stats-1"


def _open_session(store: HerSessionStore, *, session_id: str = SESSION_ID,
                  turn_id: str = TURN_ID) -> dict:
    empty_resources: dict = {"attachments": [], "digest": _digest({})}
    return store.open_session(
        session_id=session_id,
        instance_id="msi",
        agent_id="agent1",
        owner_id="owner-1",
        hashi_conversation_id="conversation-1",
        context_generation=1,
        workzone_identity="D:/workzones/agent1",
        epoch=1,
        pcm_revision=1,
        pcm={"goal": "answer the user"},
        resource_revision=1,
        resources=empty_resources,
        turn_id=turn_id,
        request_id="request-1",
        message_id="message-1",
        idempotency_key="idempotency-1",
        user_message="hello",
    )


def _line_item(**overrides) -> dict:
    item = {
        "provider_request_id": "provider-request-1",
        "engine": "deepseek",
        "model": "deepseek-chat",
        "phase": "execution",
        "input": 1_000,
        "output": 200,
        "thinking": 0,
        "token_source": "provider",
        "prompt_cache_hit_tokens": 640,
        "prompt_cache_miss_tokens": 360,
        "cost_usd": 0.0123,
        "cost_source": "provider",
        "pricing_revision": "2026-08-23.v1",
    }
    item.update(overrides)
    return item


def _checkpoint(store: HerSessionStore, *, session_id: str = SESSION_ID,
                turn_id: str = TURN_ID, messages: list[dict] | None = None) -> dict:
    return store.record_provider_context_checkpoint(
        session_id=session_id,
        turn_id=turn_id,
        provider="deepseek",
        model="deepseek-chat",
        effort="medium",
        stage="execution",
        boundary="completed_provider_response",
        messages=messages
        or [
            {"role": "system", "content": "You are HASHI, a careful assistant."},
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi there"},
        ],
    )


def _sent(
    store: HerSessionStore,
    *,
    session_id: str = SESSION_ID,
    turn_id: str = TURN_ID,
    provider_request_id: str = "provider-request-1",
    provider: str = "deepseek",
    model: str = "deepseek-chat",
    messages: list[dict] | None = None,
) -> dict:
    """Record the exact prompt one Provider request is about to send."""

    return store.record_provider_context_sent(
        session_id=session_id,
        turn_id=turn_id,
        provider=provider,
        model=model,
        stage="execution",
        provider_request_id=provider_request_id,
        messages=messages
        or [
            {"role": "system", "content": "You are HASHI, a careful assistant."},
            {"role": "user", "content": "hello"},
        ],
    )


_BIG_SYSTEM = [
    {"role": "system", "content": "You are HASHI. " + ("policy " * 400)},
    {"role": "user", "content": "hello"},
]


@pytest.fixture()
def store(tmp_path) -> HerSessionStore:
    return HerSessionStore(tmp_path / "fixed_sessions.sqlite3")


def test_totals_match_the_canonical_usage_summary(store: HerSessionStore) -> None:
    """A folded total must equal the authoritative scan it replaces."""

    _open_session(store)
    store.record_provider_requests(
        session_id=SESSION_ID,
        turn_id=TURN_ID,
        line_items=[
            _line_item(),
            _line_item(
                provider_request_id="provider-request-2",
                engine="openrouter",
                model="anthropic/claude-sonnet-4-6",
                input=2_000,
                output=400,
                thinking=120,
                prompt_cache_hit_tokens=None,
                prompt_cache_miss_tokens=None,
                cost_usd=0.0456,
                compact=True,
                retry_count=1,
            ),
        ],
    )

    stats = store.session_stats(SESSION_ID)
    canonical = store.usage_summary(SESSION_ID)["total"]

    shared = (
        "provider_requests",
        "input_tokens",
        "output_tokens",
        "thinking_tokens",
        "prompt_cache_hit_tokens",
        "prompt_cache_miss_tokens",
        "cost_usd",
        "retry_count",
        "compact_requests",
        "pricing_revisions",
    )
    assert {field: stats["totals"][field] for field in shared} == {
        field: canonical[field] for field in shared
    }
    assert stats["totals"]["cost_usd"] == pytest.approx(0.0579)
    assert stats["totals"]["compact_requests"] == 1
    assert stats["totals"]["cache_observed_requests"] == 1
    assert stats["totals"]["cache_unknown_requests"] == 1

    providers = {
        (entry["provider"], entry["model"]): entry for entry in stats["providers"]
    }
    expected = {
        (entry["provider"], entry["model"]): entry
        for entry in store.usage_summary(SESSION_ID)["providers"]
    }
    assert set(providers) == set(expected)
    for key, entry in providers.items():
        assert entry["provider_requests"] == expected[key]["provider_requests"]
        assert entry["input_tokens"] == expected[key]["input_tokens"]
        assert entry["cost_usd"] == expected[key]["cost_usd"]
        assert entry["pricing_revisions"] == expected[key]["pricing_revisions"]


def test_repeated_receipt_is_counted_once(store: HerSessionStore) -> None:
    """A replayed Provider receipt must not inflate the projection."""

    _open_session(store)
    for _ in range(3):
        store.record_provider_requests(
            session_id=SESSION_ID, turn_id=TURN_ID, line_items=[_line_item()]
        )

    stats = store.session_stats(SESSION_ID)
    assert stats["totals"]["provider_requests"] == 1
    assert stats["totals"]["input_tokens"] == 1_000
    assert stats["totals"]["cost_usd"] == pytest.approx(0.0123)
    assert store.verify_session_stats(SESSION_ID)["consistent"] is True


def test_unknown_cost_never_becomes_zero(store: HerSessionStore) -> None:
    """``unknown`` and a genuine local ``0.0`` stay distinguishable."""

    _open_session(store)
    store.record_provider_requests(
        session_id=SESSION_ID,
        turn_id=TURN_ID,
        line_items=[
            _line_item(provider_request_id="pr-unknown", cost_usd=None,
                       cost_source="unknown"),
            _line_item(provider_request_id="pr-free", engine="ollama",
                       model="local-model", cost_usd=0.0, cost_source="local_zero"),
        ],
    )

    totals = store.session_stats(SESSION_ID)["totals"]
    assert totals["cost_usd"] is None
    assert totals["cost_known_requests"] == 1
    assert totals["cost_unknown_requests"] == 1
    assert store.usage_summary(SESSION_ID)["total"]["cost_usd"] is None

    free_only = HerSessionStore(store.path.parent / "free_only.sqlite3")
    _open_session(free_only, session_id="session-free", turn_id="turn-free")
    free_only.record_provider_requests(
        session_id="session-free",
        turn_id="turn-free",
        line_items=[_line_item(cost_usd=0.0, cost_source="local_zero")],
    )
    free_totals = free_only.session_stats("session-free")["totals"]
    assert free_totals["cost_usd"] == 0.0
    assert free_totals["cost_unknown_requests"] == 0


def test_rollback_does_not_move_the_projection(store: HerSessionStore) -> None:
    """A rejected write in the same transaction leaves no phantom count."""

    _open_session(store)
    store.record_provider_requests(
        session_id=SESSION_ID, turn_id=TURN_ID, line_items=[_line_item()]
    )
    before = store.session_stats(SESSION_ID)["totals"]

    with pytest.raises(Exception):
        store.record_provider_requests(
            session_id=SESSION_ID,
            turn_id=TURN_ID,
            line_items=[
                _line_item(provider_request_id="pr-new", input=5_000),
                _line_item(provider_request_id="provider-request-1", input=9_999),
            ],
        )

    after = store.session_stats(SESSION_ID)["totals"]
    assert after == before
    assert store.verify_session_stats(SESSION_ID)["consistent"] is True


def test_context_occupancy_projects_measured_prompt_shares(
    store: HerSessionStore,
) -> None:
    """Occupancy comes from the measured prompt; shares from the sent boundary."""

    _open_session(store)
    _sent(store)
    store.record_provider_requests(
        session_id=SESSION_ID, turn_id=TURN_ID, line_items=[_line_item()]
    )

    context = store.session_stats(SESSION_ID)["context"]
    assert context["available"] is True
    assert context["tokens"] == 1_000
    assert context["token_source"] == "provider"
    assert context["turn_id"] == TURN_ID
    assert context["display_only"] is True
    assert context["components"]["available"] is True
    parts = context["components"]["parts"]
    assert parts["system"]["tokens"] > 0
    assert parts["messages"]["tokens"] > 0
    assert parts["tools"]["tokens"] == (
        1_000 - parts["system"]["tokens"] - parts["messages"]["tokens"]
    )
    assert sum(part["share"] for part in parts.values()) == pytest.approx(1.0)
    assert context["utilization"] is None


def test_utilization_requires_a_caller_supplied_window(store: HerSessionStore) -> None:
    """The store never invents a model context window."""

    _open_session(store)
    store.record_provider_requests(
        session_id=SESSION_ID, turn_id=TURN_ID, line_items=[_line_item()]
    )

    assert store.session_stats(SESSION_ID)["context"]["utilization"] is None
    utilization = store.session_stats(
        SESSION_ID, context_window_tokens=8_000
    )["context"]["utilization"]
    assert utilization == {
        "window_tokens": 8_000,
        "ratio": 0.125,
        "remaining_tokens": 7_000,
        "window_source": "caller",
    }


def test_context_components_are_unavailable_without_a_boundary(
    store: HerSessionStore,
) -> None:
    """Maintenance usage has occupancy but no sent-boundary composition."""

    _open_session(store)
    store.record_provider_requests(
        session_id=SESSION_ID, turn_id="", line_items=[_line_item(compact=True)]
    )

    context = store.session_stats(SESSION_ID)["context"]
    assert context["tokens"] == 1_000
    # The request recorded no sent prompt, so the measured total is reported
    # without a split instead of borrowing another boundary's estimate.
    assert context["components"] == {
        "available": False,
        "reason": "no_sent_context_observation",
        "occupancy_tokens": 1_000,
    }


def test_repeated_sent_context_keeps_one_observation(store: HerSessionStore) -> None:
    """Replaying one request's send must not duplicate or shift its estimate."""

    _open_session(store)
    _sent(store)
    store.record_provider_requests(
        session_id=SESSION_ID, turn_id=TURN_ID, line_items=[_line_item()]
    )
    first = store.session_stats(SESSION_ID)["context"]["components"]
    _sent(store)
    second = store.session_stats(SESSION_ID)["context"]["components"]
    assert first == second

    with sqlite3.connect(store.path) as connection:
        rows = connection.execute(
            "SELECT COUNT(*) FROM her_context_observations WHERE session_id = ?",
            (SESSION_ID,),
        ).fetchone()
    assert rows[0] == 1

    # A continuation checkpoint may still be stored for recovery; it describes a
    # boundary that a later request may already have replaced, so it must never
    # become a composition observation.
    _checkpoint(store)
    assert store.session_stats(SESSION_ID)["context"]["components"] == second
    with sqlite3.connect(store.path) as connection:
        rows = connection.execute(
            "SELECT COUNT(*) FROM her_context_observations WHERE session_id = ?",
            (SESSION_ID,),
        ).fetchone()
    assert rows[0] == 1


def test_rebuild_reproduces_the_incremental_projection(store: HerSessionStore) -> None:
    """The projection is derived: a rebuild must reproduce it exactly."""

    _open_session(store)
    _sent(store)
    store.record_provider_requests(
        session_id=SESSION_ID,
        turn_id=TURN_ID,
        line_items=[
            _line_item(),
            _line_item(
                provider_request_id="provider-request-2",
                engine="openrouter",
                model="anthropic/claude-sonnet-4-6",
                input=2_000,
                cost_usd=None,
                cost_source="unknown",
                pricing_revision="unknown",
            ),
        ],
    )
    incremental = store.session_stats(SESSION_ID, context_window_tokens=64_000)
    store.rebuild_session_stats(SESSION_ID)
    rebuilt = store.session_stats(SESSION_ID, context_window_tokens=64_000)

    assert rebuilt["totals"] == incremental["totals"]
    assert rebuilt["providers"] == incremental["providers"]
    assert rebuilt["context"] == incremental["context"]
    assert rebuilt["route"] == incremental["route"]
    assert store.verify_session_stats(SESSION_ID)["consistent"] is True


def test_verify_detects_and_rebuild_repairs_out_of_band_damage(
    store: HerSessionStore,
) -> None:
    """A damaged projection is reported, then restored from canonical facts."""

    _open_session(store)
    store.record_provider_requests(
        session_id=SESSION_ID,
        turn_id=TURN_ID,
        line_items=[_line_item(), _line_item(provider_request_id="pr-2", input=10)],
    )
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "UPDATE her_session_stats SET input_tokens = 1 WHERE session_id = ?",
            (SESSION_ID,),
        )

    verification = store.verify_session_stats(SESSION_ID)
    assert verification["consistent"] is False
    assert verification["mismatched_fields"] == ["input_tokens"]

    repaired = store.rebuild_session_stats(SESSION_ID)
    assert repaired["totals"]["input_tokens"] == 1_010
    assert repaired["totals"]["provider_requests"] == 2
    assert store.verify_session_stats(SESSION_ID)["consistent"] is True


def test_route_reports_the_serving_provider_and_effort(
    store: HerSessionStore,
) -> None:
    """The effective target is the one that served the latest request."""

    _open_session(store)
    store.freeze_turn_routing(
        session_id=SESSION_ID,
        turn_id=TURN_ID,
        routing_revision=4,
        capability_revision=2,
        pricing_revision="2026-08-23.v1",
        route_snapshot={
            "routing_mode": "flex",
            "effort": "high",
            "profiles": [
                {"name": "main", "provider": "openrouter", "model": "configured-model",
                 "reasoning": "medium"},
            ],
            "routes": {
                "direct": {"provider": "openrouter", "model": "configured-model",
                           "reasoning": "medium"},
            },
        },
    )

    before_request = store.session_stats(SESSION_ID)["route"]
    assert before_request["provider"] == "openrouter"
    assert before_request["model"] == "configured-model"
    assert before_request["effort"] == "high"
    assert before_request["observed_from_request"] is False
    assert before_request["routing_revision"] == 4
    assert before_request["pricing_revision"] == ""

    store.record_provider_requests(
        session_id=SESSION_ID, turn_id=TURN_ID, line_items=[_line_item()]
    )
    route = store.session_stats(SESSION_ID)["route"]
    assert route["provider"] == "deepseek"
    assert route["model"] == "deepseek-chat"
    assert route["observed_from_request"] is True
    assert route["pricing_revision"] == "2026-08-23.v1"


def test_empty_session_reports_zero_totals_not_unknown_money(
    store: HerSessionStore,
) -> None:
    """A Session without Provider calls has no money fact at all."""

    _open_session(store)
    stats = store.session_stats(SESSION_ID)
    assert stats["totals"]["provider_requests"] == 0
    assert stats["totals"]["cost_usd"] is None
    assert stats["totals"]["pricing_revisions"] == []
    assert stats["providers"] == []
    assert stats["context"]["available"] is False
    assert stats["route"]["provider"] == ""
    assert store.verify_session_stats(SESSION_ID)["consistent"] is True


def test_existing_database_gains_the_projection_tables(
    store: HerSessionStore,
) -> None:
    """A database written before this projection upgrades on the next open."""

    _open_session(store)
    store.record_provider_requests(
        session_id=SESSION_ID, turn_id=TURN_ID, line_items=[_line_item()]
    )
    with sqlite3.connect(store.path) as connection:
        connection.execute("DROP TABLE her_session_stats")
        connection.execute("DROP TABLE her_session_provider_stats")
        connection.execute("DROP TABLE her_context_observations")

    reopened = HerSessionStore(store.path)
    verification = reopened.verify_session_stats(SESSION_ID)
    assert verification["consistent"] is False

    rebuilt = reopened.rebuild_session_stats(SESSION_ID)
    assert rebuilt["totals"]["provider_requests"] == 1
    assert rebuilt["totals"]["input_tokens"] == 1_000
    assert reopened.verify_session_stats(SESSION_ID)["consistent"] is True


def test_compact_policy_never_reads_the_projection() -> None:
    """Automatic Compact must decide from the real next context, not this cache."""

    import orchestrator.context_compaction as compaction

    module_globals = vars(compaction)
    assert "session_stats" not in module_globals
    assert not any(
        "session_stats" in str(getattr(value, "__module__", ""))
        for value in module_globals.values()
    )


# --- Review round 2 regressions ------------------------------------------


def test_upgraded_database_reports_not_ready_then_backfills_history(
    store: HerSessionStore,
) -> None:
    """An upgraded Session must never present a partial history as its total."""

    _open_session(store)
    store.record_provider_requests(
        session_id=SESSION_ID, turn_id=TURN_ID, line_items=[_line_item()]
    )
    with sqlite3.connect(store.path) as connection:
        connection.execute("DROP TABLE her_session_stats")
        connection.execute("DROP TABLE her_session_provider_stats")
        connection.execute("DROP TABLE her_context_observations")

    upgraded = HerSessionStore(store.path)
    not_ready = upgraded.session_stats(SESSION_ID)
    assert not_ready["projection"]["status"] == "not_ready"
    assert not_ready["projection"]["complete"] is False
    assert not_ready["projection"]["backfilled_at"] == ""

    # The first receipt after the upgrade folds the whole canonical history, so
    # the total is complete instead of counting only the new row.
    upgraded.record_provider_requests(
        session_id=SESSION_ID,
        turn_id=TURN_ID,
        line_items=[_line_item(provider_request_id="provider-request-2", input=500)],
    )
    ready = upgraded.session_stats(SESSION_ID)
    assert ready["projection"]["status"] == "ready"
    assert ready["projection"]["complete"] is True
    assert ready["projection"]["backfilled_at"] != ""
    assert ready["totals"]["provider_requests"] == 2
    assert ready["totals"]["input_tokens"] == 1_500
    assert ready["totals"] == {
        **ready["totals"],
        **{
            key: value
            for key, value in upgraded.usage_summary(SESSION_ID)["total"].items()
            if key in ready["totals"]
        },
    }
    assert upgraded.verify_session_stats(SESSION_ID)["consistent"] is True

    # Replaying an already-counted receipt must not move the projection again.
    upgraded.record_provider_requests(
        session_id=SESSION_ID,
        turn_id=TURN_ID,
        line_items=[_line_item(provider_request_id="provider-request-2", input=500)],
    )
    replayed = upgraded.session_stats(SESSION_ID)
    assert replayed["totals"]["provider_requests"] == 2
    assert replayed["totals"]["input_tokens"] == 1_500


def test_sub_micro_costs_accumulate_before_rounding(store: HerSessionStore) -> None:
    """Rounding each receipt first would report real spend as a known zero."""

    _open_session(store)
    store.record_provider_requests(
        session_id=SESSION_ID,
        turn_id=TURN_ID,
        line_items=[
            _line_item(provider_request_id="tiny-1", cost_usd=0.0000004),
            _line_item(provider_request_id="tiny-2", cost_usd=0.0000004),
        ],
    )

    stats = store.session_stats(SESSION_ID)
    canonical = store.usage_summary(SESSION_ID)["total"]["cost_usd"]
    assert canonical == pytest.approx(0.000001)
    assert stats["totals"]["cost_usd"] == canonical
    assert stats["providers"][0]["cost_usd"] == canonical
    assert stats["totals"]["cost_known_requests"] == 2
    assert store.verify_session_stats(SESSION_ID)["consistent"] is True

    rebuilt = store.rebuild_session_stats(SESSION_ID)
    assert rebuilt["totals"]["cost_usd"] == canonical
    assert rebuilt["providers"][0]["cost_usd"] == canonical


def test_a_later_boundary_never_repaints_an_earlier_measurement(
    store: HerSessionStore,
) -> None:
    """The next request's boundary must not be spliced onto this measurement."""

    _open_session(store)
    _sent(store)
    store.record_provider_requests(
        session_id=SESSION_ID,
        turn_id=TURN_ID,
        line_items=[_line_item(input=2_000)],
    )
    paired = store.session_stats(SESSION_ID)["context"]
    assert paired["tokens"] == 2_000
    assert paired["components"]["available"] is True
    system_before = paired["components"]["parts"]["system"]["tokens"]

    # A second request in the same Turn stores its own, much larger boundary and
    # its own sent prompt, but has no receipt yet: the Session still reports the
    # first request's measurement and must keep the first request's split.
    _checkpoint(store, messages=_BIG_SYSTEM)
    _sent(store, provider_request_id="provider-request-2", messages=_BIG_SYSTEM)
    advanced = store.session_stats(SESSION_ID)["context"]
    assert advanced["tokens"] == 2_000
    assert advanced["components"] == paired["components"]

    rebuilt = store.rebuild_session_stats(SESSION_ID)
    assert rebuilt["context"]["tokens"] == 2_000
    assert rebuilt["context"]["components"] == paired["components"]
    assert store.verify_session_stats(SESSION_ID)["consistent"] is True

    # The second receipt moves the measurement and brings its own split.
    store.record_provider_requests(
        session_id=SESSION_ID,
        turn_id=TURN_ID,
        line_items=[
            _line_item(provider_request_id="provider-request-2", input=2_500)
        ],
    )
    repacked = store.session_stats(SESSION_ID)["context"]
    assert repacked["tokens"] == 2_500
    assert repacked["components"]["available"] is True
    assert repacked["components"]["parts"]["system"]["tokens"] > system_before
    rebuilt_again = store.rebuild_session_stats(SESSION_ID)
    assert rebuilt_again["context"] == repacked
    assert store.verify_session_stats(SESSION_ID)["consistent"] is True


# --- Review round 4 regressions ------------------------------------------
def test_verify_reports_money_and_provider_drift(store: HerSessionStore) -> None:
    """A drifted money column must be named, not averaged away."""

    _open_session(store)
    store.record_provider_requests(
        session_id=SESSION_ID, turn_id=TURN_ID, line_items=[_line_item()]
    )
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "UPDATE her_session_stats SET cost_usd = 0 WHERE session_id = ?",
            (SESSION_ID,),
        )
        connection.execute(
            "UPDATE her_session_provider_stats SET cost_usd = 0 WHERE session_id = ?",
            (SESSION_ID,),
        )

    verification = store.verify_session_stats(SESSION_ID)
    assert verification["consistent"] is False
    assert "cost_usd" in verification["mismatched_fields"]
    assert verification["mismatched_providers"] == ["deepseek/deepseek-chat"]
    assert "cost_usd" in verification["mismatched_provider_fields"][
        "deepseek/deepseek-chat"
    ]

    repaired = store.rebuild_session_stats(SESSION_ID)
    assert repaired["totals"]["cost_usd"] == pytest.approx(0.0123)
    assert store.verify_session_stats(SESSION_ID)["consistent"] is True


def test_measurement_pairs_only_with_the_request_that_sent_the_prompt(
    store: HerSessionStore,
) -> None:
    """A same-Turn boundary belonging to another request supplies no split."""

    _open_session(store)
    # The previous request's composition is stored under its own identity.
    _sent(store, messages=_BIG_SYSTEM)
    # The next request settles with a much smaller measured prompt and never
    # records what it sent; the previous boundary must not stand in for it.
    store.record_provider_requests(
        session_id=SESSION_ID,
        turn_id=TURN_ID,
        line_items=[
            _line_item(provider_request_id="provider-request-2", input=2_000)
        ],
    )

    context = store.session_stats(SESSION_ID)["context"]
    assert context["tokens"] == 2_000
    assert context["components"]["available"] is False
    assert context["components"]["reason"] == "no_sent_context_observation"
    assert context["components"]["occupancy_tokens"] == 2_000

    rebuilt = store.rebuild_session_stats(SESSION_ID)
    assert rebuilt["context"]["components"] == context["components"]
    assert store.verify_session_stats(SESSION_ID)["consistent"] is True


def test_provider_switch_does_not_borrow_a_split(store: HerSessionStore) -> None:
    """Switching Provider must not carry the previous composition across."""

    _open_session(store)
    _sent(store)
    store.record_provider_requests(
        session_id=SESSION_ID,
        turn_id=TURN_ID,
        line_items=[
            _line_item(
                provider_request_id="provider-request-2",
                engine="openrouter",
                model="anthropic/claude-sonnet-4-6",
                input=1_800,
            )
        ],
    )

    context = store.session_stats(SESSION_ID)["context"]
    assert context["tokens"] == 1_800
    assert context["provider"] == "openrouter"
    assert context["components"]["available"] is False
    assert context["components"]["reason"] == "no_sent_context_observation"


def test_sent_observation_after_the_receipt_links_the_same_request(
    store: HerSessionStore,
) -> None:
    """A receipt may settle before its own send is recorded."""

    _open_session(store)
    store.record_provider_requests(
        session_id=SESSION_ID,
        turn_id=TURN_ID,
        line_items=[_line_item(input=1_200)],
    )
    before = store.session_stats(SESSION_ID)["context"]
    assert before["components"]["available"] is False
    assert before["components"]["reason"] == "no_sent_context_observation"

    _sent(store)

    after = store.session_stats(SESSION_ID)["context"]
    assert after["tokens"] == 1_200
    assert after["components"]["available"] is True
    parts = after["components"]["parts"]
    assert parts["tools"]["tokens"] == (
        1_200 - parts["system"]["tokens"] - parts["messages"]["tokens"]
    )
    rebuilt = store.rebuild_session_stats(SESSION_ID)
    assert rebuilt["context"] == after
    assert store.verify_session_stats(SESSION_ID)["consistent"] is True


def test_verify_reports_a_split_borrowed_from_another_request(
    store: HerSessionStore,
) -> None:
    """A wrong link is named as drift instead of being averaged away."""

    _open_session(store)
    _sent(store)
    store.record_provider_requests(
        session_id=SESSION_ID,
        turn_id=TURN_ID,
        line_items=[_line_item(provider_request_id="provider-request-2")],
    )
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "UPDATE her_session_stats SET context_provider_request_id = ? "
            "WHERE session_id = ?",
            ("provider-request-1", SESSION_ID),
        )

    verification = store.verify_session_stats(SESSION_ID)
    assert verification["consistent"] is False
    assert verification["context"]["consistent"] is False
    assert "context_provider_request_id" in verification["mismatched_fields"]

    repaired = store.rebuild_session_stats(SESSION_ID)
    assert repaired["context"]["components"]["reason"] == "no_sent_context_observation"
    assert store.verify_session_stats(SESSION_ID)["consistent"] is True

# --- Send-time identity wiring -------------------------------------------


class _SentProbe:
    """Borrow the adapter's identity and observer methods without its config."""

    _provider_request_identity = OpenRouterAdapter._provider_request_identity
    _provider_call_record = OpenRouterAdapter._provider_call_record
    _observe_sent_provider_context = (
        OpenRouterAdapter._observe_sent_provider_context
    )

    def __init__(self) -> None:
        self.config = SimpleNamespace(
            name="agent1",
            engine="deepseek",
            model="deepseek-chat",
            runtime_generation_id="generation-1",
        )
        self.global_config = SimpleNamespace(instance_id="msi")
        self._provider_call_observer = None
        self._provider_context_sent_observer = None


def test_sent_context_identity_matches_the_settled_usage_receipt() -> None:
    """The pre-send identity must be the one the receipt settles under."""

    probe = _SentProbe()
    identity = probe._provider_request_identity(request_id="request-1", serial=2)
    record = probe._provider_call_record(
        request_id="request-1", serial=2, payload={"input": 10}
    )

    assert identity.startswith("hashi-provider:")
    assert record["provider_request_id"] == identity
    # A retried physical call keeps its own serial and therefore its own name.
    assert probe._provider_request_identity(
        request_id="request-1", serial=3
    ) != identity


def test_sent_context_observer_receives_the_prompt_and_its_request() -> None:
    """The observer is handed the exact messages under the call's identity."""

    probe = _SentProbe()
    seen: list[dict] = []
    probe._provider_context_sent_observer = seen.append

    messages = [{"role": "user", "content": "hello"}]
    probe._observe_sent_provider_context(
        messages=messages, request_id="request-1", provider_request_id="identity-1"
    )

    assert len(seen) == 1
    assert seen[0]["request_id"] == "request-1"
    assert seen[0]["provider_request_id"] == "identity-1"
    assert seen[0]["messages"] == messages
    assert seen[0]["messages"] is not messages


def test_a_failing_sent_context_observer_never_breaks_the_call() -> None:
    """Composition telemetry degrades to unavailable, it does not abort."""

    probe = _SentProbe()

    def explode(_: object) -> None:
        raise RuntimeError("projection store is unavailable")

    probe._provider_context_sent_observer = explode

    probe._observe_sent_provider_context(
        messages=[{"role": "user", "content": "hello"}],
        request_id="request-1",
        provider_request_id="identity-1",
    )


# --- Send-time composition on the real dispatch path ---------------------


def test_the_submitted_messages_are_read_from_the_final_payload() -> None:
    """Only a real message list on the payload counts as sendable content."""

    payload = {
        "model": "test/model",
        "messages": [{"role": "user", "content": "hi"}, "not-a-message"],
    }
    assert _sent_messages_from_payload(payload) == [
        {"role": "user", "content": "hi"}
    ]
    # A Provider-shaped payload describes no message list; guessing one would
    # split the measurement against content this request never sent.
    assert _sent_messages_from_payload({"model": "m", "input": "converted"}) is None
    assert _sent_messages_from_payload(None) is None


class _RedactingGate:
    """Outbound privacy gate stand-in that rewrites every message body."""

    def __init__(self, marker: str = "<redacted>") -> None:
        self.marker = marker
        self.calls = 0

    async def sanitize(self, payload, *, request_id=""):
        self.calls += 1
        redacted = dict(payload)
        if "messages" in payload:
            redacted["messages"] = [
                {"role": str(item.get("role") or ""), "content": self.marker}
                for item in payload.get("messages") or ()
                if isinstance(item, dict)
            ]
        return redacted


def _dispatch_adapter(root, gate) -> OpenRouterAdapter:
    """Build a real adapter wired for privacy level 2 with a stub transport."""

    config = SimpleNamespace(
        name="agent1",
        engine="openrouter-api",
        model="test/model",
        workspace_dir=root,
        system_md=None,
        extra={},
        runtime_generation_id="generation-1",
    )
    adapter = OpenRouterAdapter(
        config,
        SimpleNamespace(
            instance_id="hashi8",
            openrouter_url="https://openrouter.invalid/v1/chat",
        ),
        api_key="test-key",
    )
    adapter.tool_registry = None
    adapter.privacy_level = 2
    adapter._herv3_privacy_scope = True
    adapter._privacy_gate = gate
    adapter._ensure_client = lambda: None
    return adapter


@pytest.mark.asyncio
async def test_the_sent_observation_follows_the_privacy_rewrite(tmp_path) -> None:
    """The observed prompt is the protected payload, not the caller's list."""

    gate = _RedactingGate()
    adapter = _dispatch_adapter(tmp_path, gate)
    seen: list[dict] = []
    adapter._provider_context_sent_observer = seen.append
    adapter._call_api_once = AsyncMock(
        return_value=_APIResult("final answer", None, "stop", 400, 8)
    )

    prompt = "PRIVATE " + ("secret " * 100)
    response = await adapter.generate_response(prompt, "request-1")

    assert response.is_success is True
    submitted = adapter._call_api_once.call_args.args[0]["messages"]
    assert len(seen) == 1
    # The observation still names the request its receipt will settle under.
    assert seen[0]["provider_request_id"].startswith("hashi-provider:")
    assert seen[0]["messages"] == submitted
    assert [
        item["content"] for item in seen[0]["messages"] if item.get("role") == "user"
    ] == ["<redacted>"]
    assert prompt not in str(seen[0]["messages"])


@pytest.mark.asyncio
async def test_the_sent_observation_follows_a_capacity_rebuild(tmp_path) -> None:
    """A payload replaced by capacity preparation is what gets observed."""

    gate = _RedactingGate()
    adapter = _dispatch_adapter(tmp_path, gate)
    seen: list[dict] = []
    adapter._provider_context_sent_observer = seen.append
    adapter._call_api_once = AsyncMock(
        return_value=_APIResult("final answer", None, "stop", 400, 8)
    )

    async def rebuild(payload, *, request_id, provider_calls):
        rebuilt = dict(payload)
        rebuilt["messages"] = [
            {"role": "system", "content": "CAPACITY SUMMARY"},
            *list(payload.get("messages") or ()),
        ]
        return rebuilt

    adapter._prepare_payload_capacity = rebuild
    await adapter.generate_response("hello", "request-1")

    submitted = adapter._call_api_once.call_args.args[0]["messages"]
    # The rebuild added one message, and the replacement was re-protected
    # before submission, so the composition is observed twice over.
    assert len(submitted) == 3
    assert gate.calls == 2
    assert seen[0]["messages"] == submitted


@pytest.mark.asyncio
async def test_a_payload_without_messages_reports_the_total_only(tmp_path) -> None:
    """An undecomposable payload keeps the measurement without a split."""

    gate = _RedactingGate()
    adapter = _dispatch_adapter(tmp_path, gate)
    seen: list[dict] = []
    adapter._provider_context_sent_observer = seen.append
    adapter._call_api_once = AsyncMock(
        return_value=_APIResult("final answer", None, "stop", 2_000, 8)
    )

    async def provider_shaped(payload, *, request_id, provider_calls):
        return {"model": payload.get("model"), "input": "converted"}

    adapter._prepare_payload_capacity = provider_shaped
    await adapter.generate_response("hello", "request-1")

    assert seen == []

    store = HerSessionStore(tmp_path / "dispatch_sessions.sqlite3")
    _open_session(store)
    store.record_provider_requests(
        session_id=SESSION_ID,
        turn_id=TURN_ID,
        line_items=[_line_item(input=2_000)],
    )
    context = store.session_stats(SESSION_ID)["context"]
    assert context["tokens"] == 2_000
    assert context["components"] == {
        "available": False,
        "reason": "no_sent_context_observation",
        "occupancy_tokens": 2_000,
    }
# HASHI-Fingerprint: hfp_33eea2d47f5f423f9ff35c3d2ff4ab07
