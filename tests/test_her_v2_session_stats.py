"""Focused tests for the derived HERV3 Session statistics projection."""

from __future__ import annotations

import sqlite3

import pytest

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
    _checkpoint(store)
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
    assert context["components"] == {"available": False, "reason": "no_boundary_estimate"}


def test_repeated_checkpoint_keeps_one_observation(store: HerSessionStore) -> None:
    """Checkpoint replay must not duplicate or shift the observation."""

    _open_session(store)
    _checkpoint(store)
    store.record_provider_requests(
        session_id=SESSION_ID, turn_id=TURN_ID, line_items=[_line_item()]
    )
    first = store.session_stats(SESSION_ID)["context"]["components"]
    _checkpoint(store)
    second = store.session_stats(SESSION_ID)["context"]["components"]
    assert first == second

    with sqlite3.connect(store.path) as connection:
        rows = connection.execute(
            "SELECT COUNT(*) FROM her_context_observations WHERE session_id = ?",
            (SESSION_ID,),
        ).fetchone()
    assert rows[0] == 1


def test_rebuild_reproduces_the_incremental_projection(store: HerSessionStore) -> None:
    """The projection is derived: a rebuild must reproduce it exactly."""

    _open_session(store)
    _checkpoint(store)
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


def test_context_split_is_dropped_when_the_boundary_advances(
    store: HerSessionStore,
) -> None:
    """A newer boundary must not be spliced onto an older measurement."""

    _open_session(store)
    _checkpoint(store)
    store.record_provider_requests(
        session_id=SESSION_ID,
        turn_id=TURN_ID,
        line_items=[_line_item(input=2_000)],
    )
    paired = store.session_stats(SESSION_ID)["context"]
    assert paired["tokens"] == 2_000
    assert paired["components"]["available"] is True

    # A further checkpoint for the same Turn stores a different boundary, but no
    # new measurement exists yet.
    _checkpoint(
        store,
        messages=[
            {"role": "system", "content": "You are HASHI. " + ("policy " * 400)},
            {"role": "user", "content": "hello"},
        ],
    )
    advanced = store.session_stats(SESSION_ID)["context"]
    assert advanced["tokens"] == 2_000
    assert advanced["components"]["available"] is False
    assert advanced["components"]["reason"] == "boundary_advanced_since_measurement"
    assert advanced["components"]["occupancy_tokens"] == 2_000

    rebuilt = store.rebuild_session_stats(SESSION_ID)
    assert rebuilt["context"]["tokens"] == 2_000
    # A superseded pairing cannot be recomputed from canonical facts (the older
    # boundary's composition is no longer stored), so a rebuild degrades it to
    # the same honest answer: the total without a split.
    assert rebuilt["context"]["components"]["available"] is False
    assert store.verify_session_stats(SESSION_ID)["consistent"] is True

    # The next measurement re-pairs against the boundary now in force, so
    # consecutive boundaries on one Turn stay attributable.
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
    assert repacked["components"]["parts"]["system"]["tokens"] > paired[
        "components"
    ]["parts"]["system"]["tokens"]
    rebuilt_again = store.rebuild_session_stats(SESSION_ID)
    assert rebuilt_again["context"] == repacked
    assert store.verify_session_stats(SESSION_ID)["consistent"] is True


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
