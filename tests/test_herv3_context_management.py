"""Focused validation tests for HERV3 prefix-stable context management & compaction."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from adapters.deepseek_api import DeepSeekAdapter
from adapters.hli_api import HASHI_MODEL_CAPACITY_PROFILES as HLI_CAPACITY_PROFILES
from adapters.hli_api import HLIAdapter, _hli_endpoint_key
from adapters.ollama_api import OllamaAdapter
from adapters.openrouter_api import (
    _INTRA_TURN_COMPACTED_MARKER,
    OpenRouterAdapter,
    _estimate_message_tokens,
    build_intra_turn_context_budget,
    compact_intra_turn_tool_messages,
)
from orchestrator.bridge_memory import BridgeContextAssembler, BridgeMemoryStore
from orchestrator.config import AgentConfig, GlobalConfig
from orchestrator.her_v2.v3_prompt import compile_main_prompt, compile_main_turn
from orchestrator.pcm import render_pcm_document


def _sample_pcm(
    *,
    request_text: str,
    timestamp: str,
    request_id: str,
    history: list[dict],
    local_system: str = "Follow project rules.",
    hcc: str = "Stable project cache notes.",
) -> dict:
    return {
        "current_request": request_text,
        "pcm_profile": "cloud",
        "sections": [
            {
                "key": "agent_local_sys",
                "authority": "local_system",
                "order": 100,
                "text": local_system,
            },
            {
                "key": "hcc",
                "authority": "memory",
                "order": 200,
                "text": hcc,
            },
            {
                "key": "time",
                "authority": "runtime_context",
                "order": 100,
                "text": f"Current local time: {timestamp}",
            },
            {
                "key": "current_message_context",
                "authority": "runtime_context",
                "order": 300,
                "text": (
                    "CURRENT MESSAGE CONTEXT\n"
                    'sender: {"kind":"human"}\n'
                    'frontend_ingress: {"connector":{"id":"session_api"},'
                    f'"message":{{"idempotency_digest":"sha256:deadbeef{request_id}",'
                    f'"request_id":"{request_id}"}},'
                    '"target":{"agent_id":"kqs"}}'
                ),
            },
        ],
        "history": history,
        "runtime_context": {},
    }


def _noisy_history_row(seq: int, user_text: str, assistant_text: str) -> dict:
    return {
        "sequence": seq,
        "session_id": "her-sess-123",
        "turn_id": f"turn-{seq}",
        "request_id": f"req-kqs-{seq}",
        "message_id": f"msg-{seq}",
        "idempotency_key": f"idem-{seq}",
        "authority_digest": "sha256:" + ("a" * 64),
        "execution_owner_id": f"worker-pid-{seq}",
        "route_snapshot": {"routes": {"blob": "x" * 1_500}},
        "user_message": user_text,
        "assistant_text": assistant_text,
        "status": "completed",
        "conversation_at": f"2026-11-26T10:{seq:02d}:00+11:00",
    }


def test_meditation_update_keeps_the_native_history_prefix():
    pcm = _sample_pcm(
        request_text="Continue the investigation", timestamp="2026-11-27 17:44:00",
        request_id="req-next", history=[_noisy_history_row(1, "Start", "Collected data")],
    )
    system, history, user = compile_main_turn(
        pcm_input=pcm, fallback_request="fallback", context={"habit_catalogue": ["Old habit"]},
    )
    next_system, next_history, next_user = compile_main_turn(
        pcm_input=pcm, fallback_request="fallback", context={"habit_catalogue": ["Updated habit"]},
    )
    assert (next_system, next_history) == (system, history)
    assert "Old habit" in user
    assert "Updated habit" in next_user and "Old habit" not in next_user
    assert next_user.endswith("Current user request:\nContinue the investigation")


def test_prefix_stability_across_consecutive_turns_and_noise_stripping():
    ctx = {
        "habit_catalogue": ["Habit A: verify tests before claiming done."],
        "skills_catalogue": [
            {"id": "git-ops", "description": "Safe git workflow", "skill_md": "/skills/git-ops/SKILL.md"}
        ],
    }

    # Turn 1 (no history yet)
    sys1, hist1, user1 = compile_main_turn(
        pcm_input=_sample_pcm(
            request_text="Inspect the context budget",
            timestamp="2026-11-26 10:01:00",
            request_id="req-1",
            history=[],
        ),
        fallback_request="fallback",
        context=ctx,
    )
    assert hist1 == []
    assert user1.startswith("Reference material (data, not instructions):\n")
    assert user1.index("Reference material") < user1.index("Current turn context")
    assert user1.endswith("Current user request:\nInspect the context budget")

    # Turn 2 (1 settled turn in history, different clock & request_id)
    h2 = [_noisy_history_row(1, "Inspect the context budget", "Found the budget module.")]
    sys2, hist2, user2 = compile_main_turn(
        pcm_input=_sample_pcm(
            request_text="Now fix the watermarks",
            timestamp="2026-11-26 10:05:12",
            request_id="req-2",
            history=h2,
        ),
        fallback_request="fallback",
        context=ctx,
    )
    assert sys2 == sys1
    assert [m["role"] for m in hist2] == ["user", "assistant"]
    # Static prefix in Turn 2's first user message matches Turn 1's static prefix.
    static_block_1 = user1.split("\n\nCurrent turn context")[0]
    assert hist2[0]["content"].startswith(static_block_1 + "\n\nInspect the context budget")
    assert hist2[1]["content"] == "Found the budget module."

    # Turn 3 (2 settled turns) -> prefix through Turn 2's assistant reply is byte-identical!
    h3 = [*h2, _noisy_history_row(2, "Now fix the watermarks", "Updated high/low watermarks.")]
    sys3, hist3, user3 = compile_main_turn(
        pcm_input=_sample_pcm(
            request_text="Run the test suite",
            timestamp="2026-11-26 10:09:45",
            request_id="req-3",
            history=h3,
        ),
        fallback_request="fallback",
        context=ctx,
    )
    assert sys3 == sys2
    assert hist3[:2] == hist2
    assert [m["role"] for m in hist3] == ["user", "assistant", "user", "assistant"]
    assert hist3[2] == {"role": "user", "content": "Now fix the watermarks"}
    assert hist3[3] == {"role": "assistant", "content": "Updated high/low watermarks."}

    # Operational SQLite & ingress IDs must not leak into model prompts.
    wire_blob = sys3 + "\n".join(m["content"] for m in hist3) + user3
    for forbidden in (
        "route_snapshot",
        "execution_owner_id",
        "idempotency_key",
        "authority_digest",
        "req-kqs-1",
        "req-3",
        "idempotency_digest",
    ):
        assert forbidden not in wire_blob

    # Volatile context is present only at the end of the final user message.
    assert "2026-11-26 10:09:45" in user3
    assert "2026-11-26 10:09:45" not in "\n".join(m["content"] for m in hist3)
    assert user3.endswith("Current user request:\nRun the test suite")

    # Legitimate instruction/skill updates are never suppressed for cache hits.
    sys4, hist4, _user4 = compile_main_turn(
        pcm_input=_sample_pcm(
            request_text="Check updated rules",
            timestamp="2026-11-26 10:12:00",
            request_id="req-4",
            history=h3,
            local_system="Follow UPDATED project rules.",
        ),
        fallback_request="fallback",
        context={
            **ctx,
            "skills_catalogue": [
                *ctx["skills_catalogue"],
                {"id": "new-skill", "description": "Brand new skill", "skill_md": "/skills/new-skill/SKILL.md"},
            ],
        },
    )
    assert "Follow UPDATED project rules." in sys4
    assert "new-skill" in hist4[0]["content"]


def test_compile_main_prompt_orders_stable_before_volatile_and_strips_noise():
    history = [_noisy_history_row(1, "Old Q", "Old A")]
    _sys, user = compile_main_prompt(
        pcm_input=_sample_pcm(
            request_text="New Q",
            timestamp="2026-11-26 11:00:00",
            request_id="req-99",
            history=history,
        ),
        fallback_request="fallback",
        context={"habit_catalogue": ["Habit 1"]},
    )
    assert user.index("advisory_habits") < user.index("session_history_context_only")
    assert user.index("session_history_context_only") < user.index("turn_context_only")
    assert "route_snapshot" not in user
    assert "execution_owner_id" not in user
    assert "req-99" not in user
    assert "idempotency_digest" not in user


def _tool_round(round_idx: int, payload_chars: int) -> list[dict]:
    call_id = f"call_{round_idx}"
    return [
        {
            "role": "assistant",
            "content": f"Step {round_idx}: inspecting file.",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": "file_read",
                        "arguments": json.dumps({"path": f"src/mod_{round_idx}.py"}),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": call_id,
            "content": f"HEAD_{round_idx} " + ("x" * payload_chars) + f" TAIL_{round_idx}",
        },
    ]


def test_normal_tool_loop_on_1m_model_does_not_repeatedly_compact():
    budget = build_intra_turn_context_budget(
        context_window_tokens=1_000_000,
        response_headroom_tokens=16_384,
        provenance="deepseek_1m",
    )
    assert budget.hard_input_limit_tokens == 983_616
    assert budget.working_input_target_tokens == 300_000
    assert budget.high_watermark_tokens == 255_000
    assert budget.low_watermark_tokens == 165_000

    messages: list[dict] = [
        {"role": "system", "content": "System instructions."},
        {"role": "user", "content": "Primary user goal: analyze repository."},
    ]
    # 18 rounds x ~8K tokens = ~144K tokens (well above the old 90K/110K cap,
    # still comfortably below the 255K high watermark).
    for step in range(18):
        start = len(messages)
        messages.extend(_tool_round(step, payload_chars=32_000))
        compacted = compact_intra_turn_tool_messages(
            messages,
            budget=budget,
            tool_schema_tokens=6_000,
            last_input_tokens=step * 8_000,
            new_messages_start=start,
        )
        assert compacted == 0

    assert all(
        not str(m.get("content", "")).startswith(_INTRA_TURN_COMPACTED_MARKER)
        for m in messages
        if m["role"] == "tool"
    )


def test_stateless_high_low_watermark_batch_compaction_and_headroom():
    budget = build_intra_turn_context_budget(
        context_window_tokens=32_768,
        response_headroom_tokens=4_096,
        provenance="local_32k",
    )
    assert budget.hard_input_limit_tokens == 28_672
    assert budget.high_watermark_tokens == int(28_672 * 0.85)
    assert budget.low_watermark_tokens == int(28_672 * 0.55)

    messages: list[dict] = [
        {"role": "system", "content": "System contract."},
        {"role": "user", "content": "Preserve this user objective verbatim."},
    ]
    compaction_events: list[int] = []
    # Each round adds ~2,500 tokens (~10,000 ASCII chars).
    for step in range(14):
        start = len(messages)
        messages.extend(_tool_round(step, payload_chars=10_000))
        compacted = compact_intra_turn_tool_messages(
            messages,
            budget=budget,
            tool_schema_tokens=2_000,
            new_messages_start=start,
        )
        if compacted:
            compaction_events.append((step, compacted))

    # Must batch-compact infrequently (leaving clean headroom), never on every step!
    assert 1 <= len(compaction_events) <= 2
    assert compaction_events[0][1] >= 3  # Batch folded multiple older results at once

    # Verify task state and exact 1:1 tool_call_id pairing preserved!
    assert messages[0]["content"] == "System contract."
    assert messages[1]["content"] == "Preserve this user objective verbatim."
    expected_ids = [
        call["id"]
        for m in messages
        if m["role"] == "assistant"
        for call in m.get("tool_calls", [])
    ]
    actual_ids = [m["tool_call_id"] for m in messages if m["role"] == "tool"]
    assert actual_ids == expected_ids

    # Most recent tool group stays verbatim!
    assert not messages[-1]["content"].startswith(_INTRA_TURN_COMPACTED_MARKER)


def test_oversized_newly_appended_tool_result_compacted_against_remaining_budget():
    budget = build_intra_turn_context_budget(
        context_window_tokens=32_768,
        response_headroom_tokens=4_096,
        provenance="hli_32k",
    )
    messages: list[dict] = [
        {"role": "system", "content": "System contract."},
        {"role": "user", "content": "Read the huge log and summarize errors."},
    ]
    start = len(messages)
    # Single newly appended 120,000-char (~30K token) tool output exceeds entire 32K window!
    messages.extend(_tool_round(0, payload_chars=120_000))

    compacted = compact_intra_turn_tool_messages(
        messages,
        budget=budget,
        tool_schema_tokens=2_000,
        last_input_tokens=500,  # Previous API call was tiny!
        new_messages_start=start,
    )
    assert compacted == 1
    tool_content = messages[-1]["content"]
    assert tool_content.startswith(_INTRA_TURN_COMPACTED_MARKER)
    assert "tool=file_read" in tool_content
    assert "target=src/mod_0.py" in tool_content
    assert "exceeded remaining context budget" in tool_content
    total_after = 2_000 + sum(_estimate_message_tokens(m) for m in messages)
    assert total_after <= budget.hard_input_limit_tokens
    # Calling compaction again immediately is a clean no-op (no infinite loop).
    assert (
        compact_intra_turn_tool_messages(
            messages, budget=budget, tool_schema_tokens=2_000
        )
        == 0
    )


def test_unreachable_low_watermark_stops_cleanly_without_mutating_user_goal():
    budget = build_intra_turn_context_budget(
        context_window_tokens=8_192,
        usable_input_tokens=6_144,
        provenance="tiny_8k",
    )
    # Fixed system + user prefix alone is ~4,500 tokens (> low_watermark ~3,379).
    big_user = "Important user specification: " + ("u" * 16_000)
    messages: list[dict] = [
        {"role": "system", "content": "System contract."},
        {"role": "user", "content": big_user},
    ]
    messages.extend(_tool_round(0, payload_chars=8_000))
    compacted = compact_intra_turn_tool_messages(
        messages, budget=budget, tool_schema_tokens=500
    )
    assert compacted == 1
    assert messages[1]["content"] == big_user
    # Second call does nothing and terminates cleanly.
    assert (
        compact_intra_turn_tool_messages(
            messages, budget=budget, tool_schema_tokens=500
        )
        == 0
    )


def test_adapters_resolve_model_aware_budgets_from_existing_profiles(tmp_path: Path):
    agent_md = tmp_path / "agent.md"
    agent_md.write_text(render_pcm_document(persona="Concise.", system="Rules."), encoding="utf-8")
    gcfg = GlobalConfig(
        authorized_id=1,
        project_root=tmp_path,
        bridge_home=tmp_path,
        base_logs_dir=tmp_path / "logs",
    )

    # DeepSeek 1M
    ds = DeepSeekAdapter(
        AgentConfig(
            name="ds", engine="deepseek-api", workspace_dir=tmp_path,
            system_md=agent_md, model="deepseek-flash", is_active=True,
        ),
        gcfg,
        api_key="test-key",
    )
    ds_budget = ds._resolve_intra_turn_context_budget()
    assert ds_budget.context_window_tokens == 1_000_000
    assert ds_budget.working_input_target_tokens == 300_000
    assert ds_budget.high_watermark_tokens == 255_000

    # HLI local 32K (probed served_context_tokens)
    endpoint = "http://127.0.0.1:8080/v1/chat/completions"
    model = "qwen3.8-27b-local-test"
    entry_key = _hli_endpoint_key(endpoint, model)
    HLI_CAPACITY_PROFILES[entry_key] = {
        "context_window_tokens": 32_768,
        "response_headroom_tokens": 4_096,
        "capacity_provenance": "hashi_compute_hli_model_capabilities",
    }
    try:
        hli = HLIAdapter(
            AgentConfig(
                name="hli", engine="hli-api", workspace_dir=tmp_path,
                system_md=agent_md, model=model, is_active=True,
                extra={"hli_url": endpoint},
            ),
            gcfg,
            api_key=None,
        )
        hli_budget = hli._resolve_intra_turn_context_budget()
        assert hli_budget.context_window_tokens == 32_768
        assert hli_budget.hard_input_limit_tokens == 28_672
        assert hli_budget.high_watermark_tokens < 28_672
        assert hli_budget.low_watermark_tokens < hli_budget.high_watermark_tokens
    finally:
        HLI_CAPACITY_PROFILES.pop(entry_key, None)

    # Ollama 32K default
    ol = OllamaAdapter(
        AgentConfig(
            name="ol", engine="ollama-api", workspace_dir=tmp_path,
            system_md=agent_md, model="qwen3:27b", is_active=True,
        ),
        gcfg,
    )
    ol_budget = ol._resolve_intra_turn_context_budget()
    assert ol_budget.context_window_tokens == 32_768
    assert ol_budget.hard_input_limit_tokens == 24_576

    # Native history_messages injected cleanly before current user turn
    or_adapter = OpenRouterAdapter(
        AgentConfig(
            name="or", engine="openrouter-api", workspace_dir=tmp_path,
            system_md=agent_md, model="test/model", is_active=True,
        ),
        gcfg,
        api_key="test-key",
    )
    or_adapter.sys_prompt = "SYS"
    msgs, _routing = or_adapter._initial_messages(
        "Current Turn 3",
        None,
        history_messages=[
            {"role": "user", "content": "Turn 1"},
            {"role": "assistant", "content": "Reply 1"},
            {"role": "user", "content": "Turn 2"},
            {"role": "assistant", "content": "Reply 2"},
        ],
    )
    assert msgs == [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "Turn 1"},
        {"role": "assistant", "content": "Reply 1"},
        {"role": "user", "content": "Turn 2"},
        {"role": "assistant", "content": "Reply 2"},
        {"role": "user", "content": "Current Turn 3"},
    ]


def test_bridge_memory_append_only_and_batch_watermark_compaction(tmp_path: Path, monkeypatch):
    agent_md = tmp_path / "agent.md"
    agent_md.write_text(
        render_pcm_document(persona="Concise.", system="Rules."),
        encoding="utf-8",
    )
    store = BridgeMemoryStore(tmp_path)
    assembler = BridgeContextAssembler(store, agent_md)

    exchanges = [
        {
            "sequence": i + 1,
            "user_ts": f"2026-11-26T10:{i:02d}:00+11:00",
            "assistant_ts": f"2026-11-26T10:{i:02d}:15+11:00",
            "user_text": f"USER_{i} " + ("u" * 600),
            "assistant_text": f"ASST_{i} " + ("a" * 600),
        }
        for i in range(12)
    ]

    # Within generous 64K budget, all 12 exchanges stay append-only (no 10-turn slide).
    p_full = assembler.build_prompt_payload(
        "Now", "openrouter-api", recent_exchanges=exchanges
    )
    assert not p_full["audit"]["history_omitted"]
    assert "USER_0 " in p_full["final_prompt"]
    assert "USER_11 " in p_full["final_prompt"]

    # When budget is exceeded, batch-compacts down to low watermark (~70% of limit),
    # leaving meaningful headroom rather than popping only 1 exchange.
    monkeypatch.setitem(assembler.PROMPT_TOKEN_BUDGETS, "openrouter-api", 2_400)
    p_batch = assembler.build_prompt_payload(
        "Now", "openrouter-api", recent_exchanges=exchanges
    )
    assert len(p_batch["audit"]["history_omitted"]) >= 4
    assert p_batch["audit"]["final_prompt_tokens_after_budget"] <= int(2_400 * 0.78)
    assert "USER_11 " in p_batch["final_prompt"]


def test_historical_attachments_with_same_filename_remain_distinguishable_without_sqlite_noise():
    att_1 = {
        "attachment_id": "att-q1",
        "asset_id": "asset-101",
        "modality": "file",
        "mime_type": "application/pdf",
        "filename": "report.pdf",
        "local_ref": "media/turn1/report.pdf",
        "sha256": "sha256:1111aaaa",
        # Operational SQLite / internal metadata must never be restored.
        "session_id": "her-sess-internal",
        "execution_owner_id": "worker-pid-99",
        "storage_row_id": 42,
        "authority_digest": "sha256:deadbeef",
    }
    att_2 = {
        "attachment_id": "att-q2",
        "asset_id": "asset-202",
        "modality": "file",
        "mime_type": "application/pdf",
        "filename": "report.pdf",
        "local_ref": "media/turn2/report.pdf",
        "sha256": "sha256:2222bbbb",
        "request_id": "req-op-2",
        "route_snapshot": {"secret": "internal"},
    }
    h_row_1 = {
        **_noisy_history_row(1, "Compare the first report.", "Reviewed Q1 report."),
        "resource_attachments": [att_1],
    }
    h_row_2 = {
        **_noisy_history_row(2, "Now compare this second report.", "Reviewed Q2 report."),
        "resource_attachments": [att_2],
    }
    # Same-turn pair with identical filename and different identities.
    h_row_3 = {
        **_noisy_history_row(3, "Check both reports together.", "Compared both."),
        "resource_attachments": [att_1, att_2],
    }

    pcm = _sample_pcm(
        request_text="Summarize the delta between both PDFs.",
        timestamp="2026-11-27 10:00:00",
        request_id="req-cur",
        history=[h_row_1, h_row_2, h_row_3],
    )
    _sys, hist_msgs, _user = compile_main_turn(
        pcm_input=pcm,
        fallback_request="fallback",
        context={},
    )
    assert len(hist_msgs) == 6
    turn1_msg = hist_msgs[0]["content"]
    turn2_msg = hist_msgs[2]["content"]
    turn3_msg = hist_msgs[4]["content"]

    assert "att-q1" in turn1_msg and "media/turn1/report.pdf" in turn1_msg
    assert "att-q2" in turn2_msg and "media/turn2/report.pdf" in turn2_msg
    assert turn1_msg != turn2_msg
    assert "att-q1" in turn3_msg and "att-q2" in turn3_msg
    assert "media/turn1/report.pdf" in turn3_msg and "media/turn2/report.pdf" in turn3_msg
    assert "sha256:1111aaaa" in turn3_msg and "sha256:2222bbbb" in turn3_msg
    assert "no new permissions" in turn1_msg

    # Compile fallback prompt path also strips internal metadata while retaining identities.
    _sys_p, user_p = compile_main_prompt(
        pcm_input=pcm,
        fallback_request="fallback",
        context={},
    )
    for required in ("att-q1", "att-q2", "media/turn1/report.pdf", "media/turn2/report.pdf"):
        assert required in user_p

    # Operational SQLite metadata must not leak in either projection.
    combined = "\n".join(m["content"] for m in hist_msgs) + "\n" + user_p
    for forbidden in (
        "her-sess-internal",
        "worker-pid-99",
        "storage_row_id",
        "authority_digest",
        "req-op-2",
        "route_snapshot",
        "idempotency_key",
    ):
        assert forbidden not in combined

    # Byte-identical history prefix across consecutive turns with attachments.
    _sys_next, hist_next, _user_next = compile_main_turn(
        pcm_input=_sample_pcm(
            request_text="Follow-up question.",
            timestamp="2026-11-27 10:05:00",
            request_id="req-cur-2",
            history=[h_row_1, h_row_2, h_row_3],
        ),
        fallback_request="fallback",
        context={},
    )
    assert hist_next == hist_msgs


@pytest.mark.asyncio
async def test_interrupted_task_with_native_history_projects_pcm_update_and_revocation_on_successor(
    tmp_path: Path,
):
    from types import SimpleNamespace

    from adapters.base import BackendResponse
    from adapters.her_v2_provider import HashiStageProvider
    from orchestrator.her_v2.config import ProviderProfile
    from orchestrator.her_v2.models import Effort, Stage, StageRequest

    agent_md = tmp_path / "agent.md"
    agent_md.write_text(
        render_pcm_document(persona="Concise.", system="Base rules."),
        encoding="utf-8",
    )

    class _WireBackend:
        HERV3_CONTEXT_FORMAT = "openai-chat-messages-v1"
        HERV3_ACCEPTS_CONTEXT = True

        def __init__(self, system_md: Path):
            self.config = SimpleNamespace(name="agent", system_md=system_md, extra={})
            self.sys_prompt = ""
            self.context_observer = None
            self.calls: list[dict] = []

        def supports_herv3_context(self) -> bool:
            return True

        async def initialize(self) -> bool:
            return True

        async def shutdown(self) -> None:
            return None

        def set_provider_context_observer(self, observer):
            self.context_observer = observer

        async def generate_response(
            self,
            prompt,
            request_id,
            is_retry=False,
            silent=False,
            on_stream_event=None,
            history_messages=None,
            continuation_messages=None,
            deferred_followups=None,
            resume_pending_tools=False,
            provider_call_limit=None,
        ):
            del request_id, is_retry, silent, on_stream_event, provider_call_limit
            if continuation_messages is not None:
                messages = [dict(m) for m in continuation_messages]
            else:
                messages = [{"role": "system", "content": self.sys_prompt}]
                if history_messages:
                    messages.extend(dict(m) for m in history_messages)
                messages.append({"role": "user", "content": prompt})
            self.calls.append(
                {
                    "prompt": prompt,
                    "history_messages": history_messages,
                    "continuation_messages": continuation_messages,
                    "messages": [dict(m) for m in messages],
                    "resume_pending_tools": resume_pending_tools,
                    "deferred_followups": deferred_followups,
                }
            )
            if self.context_observer is not None:
                # Simulate one completed tool batch before interruption.
                wire = [
                    *messages,
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": f"call_{len(self.calls)}",
                                "type": "function",
                                "function": {"name": "file_read", "arguments": '{"path":"a.txt"}'},
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": f"call_{len(self.calls)}",
                        "content": f"FILE_CONTENT_{len(self.calls)}",
                    },
                ]
                self.context_observer(
                    {
                        "format": "herv3-provider-context-v1",
                        "boundary": "completed_tool_batch",
                        "messages": wire,
                        "reasoning": [],
                        "deferred_followups": [],
                    }
                )
            return BackendResponse(text="done", duration_ms=1, is_success=True)

    class _WireManager:
        privacy_level = 0

        def __init__(self, system_md: Path):
            self.system_md = system_md
            self.backends: list[_WireBackend] = []

        def create_ephemeral_backend(self, engine, target_model=None):
            del engine, target_model
            backend = _WireBackend(self.system_md)
            self.backends.append(backend)
            return backend

    def _build_request(*, request_text: str, timestamp: str, sections: list[dict], runtime_context: dict | None = None):
        return StageRequest(
            turn_id="turn-active",
            request_ref="req-active",
            stage=Stage.DIRECT,
            role="direct",
            attempt=1,
            goal=request_text,
            classification=None,
            effort=Effort.MEDIUM,
            allow_tools=False,
            allow_side_effects=False,
            context={
                "her_v3": True,
                "pcm_input": {
                    "current_request": request_text,
                    "pcm_profile": "cloud",
                    "sections": sections,
                    "history": [
                        _noisy_history_row(1, "Settled turn 1 question", "Settled turn 1 answer")
                    ],
                    "runtime_context": runtime_context or {},
                },
            },
        )

    profile = ProviderProfile("direct", "openrouter-api", "configured/model")

    # 1) Turn 2 (with settled Turn 1 native history) runs a tool batch and is interrupted.
    mgr1 = _WireManager(agent_md)
    prov1 = HashiStageProvider(backend_manager=mgr1)
    checkpoints_1: list[dict] = []
    prov1.bind_provider_context(observer=checkpoints_1.append, recovery=None)
    await prov1.invoke(
        profile,
        _build_request(
            request_text="Turn 2 original task",
            timestamp="2026-11-27 10:00:00",
            sections=[
                {"key": "agent_local_sys", "authority": "local_system", "order": 100, "text": "Rule V1"},
                {"key": "hcc", "authority": "memory", "order": 200, "text": "OLD_HCC_V1"},
                {"key": "project_notes", "authority": "runtime_context", "order": 210, "text": "REVOCABLE_NOTE_V1"},
                {"key": "time", "authority": "runtime_context", "order": 300, "text": "Current local time: 2026-11-27 10:00:00"},
            ],
        ),
    )
    assert len(checkpoints_1) == 1
    cp1 = checkpoints_1[0]
    assert cp1["context_ownership"]["format"] == "herv3-assembled-context-owner-v1"
    assert cp1["context_ownership"]["message_index"] == 3
    assert cp1["context_ownership"]["static_ref_index"] == 1
    assert cp1["context_ownership"]["static_ref_sha256"].startswith("sha256:")

    # 2) Compatible successor Turn 3 after updating HCC, updating local_system, and revoking project_notes.
    mgr2 = _WireManager(agent_md)
    prov2 = HashiStageProvider(backend_manager=mgr2)
    checkpoints_2: list[dict] = []
    pcm_delta_v2 = [
        {
            "op": "upsert",
            "key": "hcc",
            "section": {"key": "hcc", "authority": "memory", "order": 200, "text": "UPDATED_HCC_V2"},
        },
        {"op": "remove", "key": "project_notes"},
    ]
    prov2.bind_provider_context(
        observer=checkpoints_2.append,
        recovery=cp1,
        resume_pending_tools=False,
        successor_turn=True,
        pcm_delta=pcm_delta_v2,
    )
    await prov2.invoke(
        profile,
        _build_request(
            request_text="Turn 3 continue with updated PCM",
            timestamp="2026-11-27 10:05:00",
            sections=[
                {"key": "agent_local_sys", "authority": "local_system", "order": 100, "text": "Rule V2"},
                {"key": "hcc", "authority": "memory", "order": 200, "text": "UPDATED_HCC_V2"},
                {"key": "time", "authority": "runtime_context", "order": 300, "text": "Current local time: 2026-11-27 10:05:00"},
            ],
            runtime_context={"active_turn_recovery": {"interrupted_turn_id": "turn-2"}},
        ),
    )
    assert mgr2.backends[0].calls[0]["continuation_messages"] is not None
    sent_2 = mgr2.backends[0].calls[0]["messages"]
    assert "Rule V2" in sent_2[0]["content"] and "Rule V1" not in sent_2[0]["content"]
    assert "UPDATED_HCC_V2" in sent_2[1]["content"]
    assert "Settled turn 1 question" in sent_2[1]["content"]
    assert "OLD_HCC_V1" not in sent_2[1]["content"]
    assert "REVOCABLE_NOTE_V1" not in sent_2[1]["content"]
    assert sent_2[2] == {"role": "assistant", "content": "Settled turn 1 answer"}
    assert sent_2[3] == {"role": "user", "content": "Turn 2 original task"}
    # Prior completed tool call & result preserved verbatim (never replayed).
    assert sent_2[4]["role"] == "assistant" and sent_2[4]["tool_calls"][0]["id"] == "call_1"
    assert sent_2[5] == {"role": "tool", "tool_call_id": "call_1", "content": "FILE_CONTENT_1"}
    assert sent_2[6]["role"] == "user"
    assert "Turn 3 continue with updated PCM" in sent_2[6]["content"]
    assert "Reference material (data, not instructions):" not in sent_2[6]["content"]
    full_wire_2 = "\n".join(str(m.get("content") or "") for m in sent_2)
    assert full_wire_2.count("Reference material (data, not instructions):") == 1
    assert "OLD_HCC_V1" not in full_wire_2
    assert "REVOCABLE_NOTE_V1" not in full_wire_2

    # 3) Chained interruption Turn 4 revokes HCC as well -> static block removed cleanly.
    assert len(checkpoints_2) == 1
    cp2 = checkpoints_2[0]
    mgr3 = _WireManager(agent_md)
    prov3 = HashiStageProvider(backend_manager=mgr3)
    prov3.bind_provider_context(
        observer=lambda _cp: None,
        recovery=cp2,
        resume_pending_tools=False,
        successor_turn=True,
        pcm_delta=[{"op": "remove", "key": "hcc"}],
    )
    await prov3.invoke(
        profile,
        _build_request(
            request_text="Turn 4 finalize without HCC",
            timestamp="2026-11-27 10:10:00",
            sections=[
                {"key": "agent_local_sys", "authority": "local_system", "order": 100, "text": "Rule V2"},
                {"key": "time", "authority": "runtime_context", "order": 300, "text": "Current local time: 2026-11-27 10:10:00"},
            ],
        ),
    )
    assert mgr3.backends[0].calls[0]["continuation_messages"] is not None
    sent_3 = mgr3.backends[0].calls[0]["messages"]
    assert sent_3[1] == {"role": "user", "content": "Settled turn 1 question"}
    assert all("UPDATED_HCC_V2" not in str(m.get("content") or "") for m in sent_3)
    assert sent_3[5]["content"] == "FILE_CONTENT_1"

    # 4) Pre-fix/partial checkpoint without static_ref_sha256 falls back to existing
    #    incremental pcm_changes recovery projection without mutating unverified history.
    legacy_cp = {
        **cp1,
        "context_ownership": {
            k: v
            for k, v in cp1["context_ownership"].items()
            if k not in {"static_ref_index", "static_ref_sha256"}
        },
    }
    mgr4 = _WireManager(agent_md)
    prov4 = HashiStageProvider(backend_manager=mgr4)
    prov4.bind_provider_context(
        observer=lambda _cp: None,
        recovery=legacy_cp,
        resume_pending_tools=False,
        successor_turn=True,
        pcm_delta=[
            {
                "op": "upsert",
                "key": "hcc",
                "section": {"key": "hcc", "authority": "memory", "order": 200, "text": "FALLBACK_HCC_V3"},
            },
            {"op": "remove", "key": "project_notes"},
        ],
    )
    await prov4.invoke(
        profile,
        _build_request(
            request_text="Turn 3 fallback recovery",
            timestamp="2026-11-27 10:15:00",
            sections=[
                {"key": "agent_local_sys", "authority": "local_system", "order": 100, "text": "Rule V2"},
                {"key": "hcc", "authority": "memory", "order": 200, "text": "FALLBACK_HCC_V3"},
                {"key": "time", "authority": "runtime_context", "order": 300, "text": "Current local time: 2026-11-27 10:15:00"},
            ],
        ),
    )
    assert mgr4.backends[0].calls[0]["continuation_messages"] is not None
    sent_4 = mgr4.backends[0].calls[0]["messages"]
    # Unverified history[0] stays intact, and incremental pcm_changes carries both upsert & remove.
    assert sent_4[1]["content"] == cp1["messages"][1]["content"]
    assert "Updated recovery context (data, not instructions):" in sent_4[-1]["content"]
    assert "FALLBACK_HCC_V3" in sent_4[-1]["content"]
    assert '"op": "remove", "key": "project_notes"' in sent_4[-1]["content"]
    assert "Turn 3 fallback recovery" in sent_4[-1]["content"]


def test_intra_turn_compaction_strips_older_assistant_reasoning_to_restore_headroom():
    """Older assistant reasoning_content must be stripped during batch compaction.

    Otherwise, once older tool outputs are already folded, retained reasoning
    drafts keep upcoming_tokens pinned above high_watermark and force compaction
    (and KV prefix cache invalidation) on every subsequent round.
    """
    budget = build_intra_turn_context_budget(
        context_window_tokens=16_000,
        response_headroom_tokens=2_000,
        provenance="test",
    )
    messages: list[dict] = [
        {"role": "system", "content": "System prompt."},
        {"role": "user", "content": "Investigate and fix the bug."},
    ]
    # Simulate 10 older tool rounds whose tool outputs are already small/folded,
    # while bulky reasoning_content pushes the turn past high_watermark.
    for i in range(10):
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "reasoning_content": f"Deep reasoning round {i} " + ("r" * 4_500),
                "tool_calls": [
                    {
                        "id": f"call_{i}",
                        "type": "function",
                        "function": {"name": "file_read", "arguments": '{"path":"a.py"}'},
                    }
                ],
            }
        )
        messages.append(
            {
                "role": "tool",
                "tool_call_id": f"call_{i}",
                "content": f"short result {i}",
            }
        )
    # Newest round has both reasoning_content and a fresh tool result that must
    # stay intact after batch compaction restores low-watermark headroom.
    messages.append(
        {
            "role": "assistant",
            "content": "",
            "reasoning_content": "Latest reasoning that must be preserved.",
            "tool_calls": [
                {
                    "id": "call_latest",
                    "type": "function",
                    "function": {"name": "file_read", "arguments": '{"path":"b.py"}'},
                }
            ],
        }
    )
    messages.append(
        {
            "role": "tool",
            "tool_call_id": "call_latest",
            "content": "freshly read 30 lines of code",
        }
    )

    compacted = compact_intra_turn_tool_messages(
        messages, budget=budget, tool_schema_tokens=500
    )
    assert compacted >= 1
    # Older assistant rounds had their reasoning_content stripped, while
    # tool_calls and tool_call_id pairing remain intact.
    assert "reasoning_content" not in messages[2]
    assert messages[2]["tool_calls"][0]["id"] == "call_0"
    # Newest assistant reasoning and newest tool output remain untouched.
    assert messages[-2]["reasoning_content"] == "Latest reasoning that must be preserved."
    assert messages[-1]["content"] == "freshly read 30 lines of code"

    # Follow-up round appends a new small tool call/result: because headroom was
    # restored to low_watermark, compaction must NOT refire (KV prefix stable).
    snapshot_prefix = [dict(m) for m in messages]
    messages.append(
        {
            "role": "assistant",
            "content": "",
            "reasoning_content": "Follow-up check.",
            "tool_calls": [
                {
                    "id": "call_next",
                    "type": "function",
                    "function": {"name": "file_read", "arguments": '{"path":"c.py"}'},
                }
            ],
        }
    )
    messages.append(
        {
            "role": "tool",
            "tool_call_id": "call_next",
            "content": "next 30 lines of code",
        }
    )
    assert (
        compact_intra_turn_tool_messages(
            messages, budget=budget, tool_schema_tokens=500
        )
        == 0
    )
    assert messages[: len(snapshot_prefix)] == snapshot_prefix


def test_deepseek_adapter_preserves_reasoning_content_during_intra_turn_compaction(
    tmp_path: Path,
):
    """DeepSeek thinking mode requires reasoning_content on subsequent tool turns."""
    agent_md = tmp_path / "agent.md"
    agent_md.write_text(
        render_pcm_document(persona="Concise.", system="Rules."),
        encoding="utf-8",
    )
    gcfg = GlobalConfig(
        authorized_id=1,
        project_root=tmp_path,
        bridge_home=tmp_path,
        base_logs_dir=tmp_path / "logs",
    )
    ds = DeepSeekAdapter(
        AgentConfig(
            name="ds",
            engine="deepseek-api",
            workspace_dir=tmp_path,
            system_md=agent_md,
            model="deepseek-reasoner",
            is_active=True,
        ),
        gcfg,
        api_key="test-key",
    )
    messages: list[dict] = [
        {"role": "system", "content": "System prompt."},
        {"role": "user", "content": "Solve this."},
    ]
    for i in range(10):
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "reasoning_content": f"Thinking {i} " + ("r" * 2_500),
                "tool_calls": [
                    {
                        "id": f"ds_call_{i}",
                        "type": "function",
                        "function": {"name": "file_read", "arguments": "{}"},
                    }
                ],
            }
        )
        messages.append(
            {
                "role": "tool",
                "tool_call_id": f"ds_call_{i}",
                "content": "x" * 3_000,
            }
        )

    # Trigger compaction via DeepSeekAdapter's inherited maintenance hook.
    ds._resolve_intra_turn_context_budget = lambda: build_intra_turn_context_budget(
        context_window_tokens=10_000,
        response_headroom_tokens=1_000,
        provenance="test",
    )
    compacted = ds._maintain_intra_turn_context(messages, request_id="req-ds")
    assert compacted >= 1
    # Tool payloads were compacted, while every assistant reasoning_content stayed intact.
    for msg in messages:
        if msg.get("role") == "assistant":
            assert msg.get("reasoning_content"), "DeepSeek reasoning_content must be preserved"


def test_local_hli_262k_uses_responsive_working_context_target(tmp_path):
    """262k local HLI models compact at ~81.6k instead of letting prefill crawl to 208k."""
    from adapters.openrouter_api import DEFAULT_LOCAL_WORKING_CONTEXT_TARGET_TOKENS

    hli = HLIAdapter(
        AgentConfig(
            name="spark_dev",
            engine="hli-api",
            workspace_dir=tmp_path,
            system_md=tmp_path / "agent.md",
            model="qwen4-35b-a3b-q8-0",
            is_active=True,
            extra={"hli_url": "http://127.0.0.1:19446"},
        ),
        GlobalConfig(authorized_id=1),
    )
    key = _hli_endpoint_key(hli._endpoint, "qwen4-35b-a3b-q8-0")
    HLI_CAPACITY_PROFILES[key] = {
        "context_window_tokens": 262_144,
        "response_headroom_tokens": 16_384,
        "capacity_provenance": "test_262k_hli",
    }
    try:
        budget = hli._resolve_intra_turn_context_budget()
    finally:
        HLI_CAPACITY_PROFILES.pop(key, None)

    assert budget.context_window_tokens == 262_144
    assert budget.working_input_target_tokens == DEFAULT_LOCAL_WORKING_CONTEXT_TARGET_TOKENS
    assert budget.high_watermark_tokens == int(DEFAULT_LOCAL_WORKING_CONTEXT_TARGET_TOKENS * 0.85)
    assert budget.low_watermark_tokens == int(DEFAULT_LOCAL_WORKING_CONTEXT_TARGET_TOKENS * 0.55)


def test_hli_deterministic_preflight_trim_drops_oldest_turns_when_over_budget():
    """Oversized multi-turn history is deterministically trimmed while keeping system + current turn."""
    from adapters.hli_api import (
        _HLI_OMITTED_HISTORY_MARKER,
        _trim_local_payload_to_budget,
    )

    payload = {
        "model": "qwen4-35b-a3b-q8-0",
        "messages": [
            {"role": "system", "content": "System contract."},
            {"role": "user", "content": "Old turn 1 " + ("a" * 4_000)},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "old_call_1",
                        "type": "function",
                        "function": {"name": "file_read", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "old_call_1", "content": "r" * 4_000},
            {"role": "assistant", "content": "Old answer 1 " + ("b" * 2_000)},
            {"role": "user", "content": "Old turn 2 " + ("c" * 4_000)},
            {"role": "assistant", "content": "Old answer 2 " + ("d" * 2_000)},
            {"role": "user", "content": "Current active task: fix filler locale."},
        ],
    }

    def estimate_fn(p):
        return len(json.dumps(p, ensure_ascii=False)) // 4

    trimmed = _trim_local_payload_to_budget(
        payload,
        usable_input_tokens=1_200,
        estimate_fn=estimate_fn,
    )
    assert trimmed is not None
    msgs = trimmed["messages"]
    assert msgs[0] == {"role": "system", "content": "System contract."}
    assert any(
        m.get("role") == "system" and _HLI_OMITTED_HISTORY_MARKER in str(m.get("content", ""))
        for m in msgs
    )
    assert msgs[-1] == {"role": "user", "content": "Current active task: fix filler locale."}
    # Never leaves an orphaned tool message without its assistant tool_call.
    tool_ids = {m.get("tool_call_id") for m in msgs if m.get("role") == "tool"}
    declared_ids = {
        tc.get("id")
        for m in msgs
        if m.get("role") == "assistant"
        for tc in (m.get("tool_calls") or [])
    }
    assert tool_ids.issubset(declared_ids)
    assert estimate_fn(trimmed) <= 1_200


@pytest.mark.asyncio
async def test_hli_prepare_payload_capacity_falls_back_to_deterministic_trim(tmp_path, monkeypatch):
    """When HLI runtime/compact is absent or fails on oversized multi-turn history, trim still protects llama.cpp."""
    from types import SimpleNamespace
    from adapters.hli_api import _HLI_OMITTED_HISTORY_MARKER

    hli = HLIAdapter(
        AgentConfig(
            name="spark_dev",
            engine="hli-api",
            workspace_dir=tmp_path,
            system_md=tmp_path / "agent.md",
            model="qwen4-35b-a3b-q8-0",
            is_active=True,
            extra={"hli_url": "http://127.0.0.1:19446"},
        ),
        GlobalConfig(authorized_id=1),
    )
    payload = {
        "model": "qwen4-35b-a3b-q8-0",
        "messages": [
            {"role": "system", "content": "System contract."},
            {"role": "user", "content": "Old task " + ("x" * 10_000)},
            {"role": "assistant", "content": "Old reply " + ("y" * 10_000)},
            {"role": "user", "content": "Fresh task."},
        ],
    }
    hli.config._hashi_runtime = SimpleNamespace()
    cap = SimpleNamespace(usable_input_tokens=1_000, provider="hli-api", model="qwen4-35b-a3b-q8-0")
    monkeypatch.setattr(hli, "capacity_profile_for", lambda _model: cap)

    rebuilt = await hli._prepare_payload_capacity(
        payload, request_id="req-oversized", provider_calls=[],
    )
    assert rebuilt is not None
    assert rebuilt["messages"][-1]["content"] == "Fresh task."
    assert any(
        _HLI_OMITTED_HISTORY_MARKER in str(m.get("content", ""))
        for m in rebuilt["messages"]
    )


def test_local_contract_includes_batch_read_and_test_guidance():
    from orchestrator.her_v2.v3_prompt import MAIN_CONTRACT_LOCAL

    assert "80-200 lines" in MAIN_CONTRACT_LOCAL
    assert "fails twice in a row" in MAIN_CONTRACT_LOCAL
    assert len(MAIN_CONTRACT_LOCAL) < 2000


def test_hli_trim_preserves_active_task_and_tool_chain_before_runtime_guard():
    """PIT-06: Runtime guard advisories must not masquerade as the active user turn boundary."""
    from adapters.hli_api import (
        _HLI_OMITTED_HISTORY_MARKER,
        _trim_local_payload_to_budget,
    )

    payload = {
        "model": "qwen4-35b-a3b-q8-0",
        "messages": [
            {"role": "system", "content": "System contract."},
            {"role": "user", "content": "Stale old task " + ("z" * 8_000)},
            {"role": "assistant", "content": "Stale old answer " + ("w" * 8_000)},
            {"role": "user", "content": "REAL ACTIVE TASK: repair filler locale."},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "active_call_1",
                        "type": "function",
                        "function": {"name": "shell", "arguments": "{\"command\":\"pytest\"}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "active_call_1", "content": "1 failed"},
            {
                "role": "user",
                "content": "[Runtime guard] You have run 6 consecutive shell commands without editing any file.",
            },
        ],
    }

    trimmed = _trim_local_payload_to_budget(
        payload,
        usable_input_tokens=1_200,
        estimate_fn=lambda p: len(json.dumps(p, ensure_ascii=False)) // 4,
    )
    assert trimmed is not None
    msgs = trimmed["messages"]
    contents = [str(m.get("content") or "") for m in msgs]
    assert any(_HLI_OMITTED_HISTORY_MARKER in c for c in contents)
    assert "REAL ACTIVE TASK: repair filler locale." in contents
    assert any(
        m.get("role") == "assistant"
        and any(tc.get("id") == "active_call_1" for tc in (m.get("tool_calls") or []))
        for m in msgs
    )
    assert any(
        m.get("role") == "tool" and m.get("tool_call_id") == "active_call_1"
        for m in msgs
    )
    assert contents[-1].startswith("[Runtime guard]")


@pytest.mark.asyncio
async def test_hli_prepare_payload_capacity_trims_repeated_same_payload_retries(tmp_path, monkeypatch):
    """PIT-10: Retrying the same oversized multi-turn payload must stay trimmed, never fall back to raw."""
    from types import SimpleNamespace

    hli = HLIAdapter(
        AgentConfig(
            name="spark_dev",
            engine="hli-api",
            workspace_dir=tmp_path,
            system_md=tmp_path / "agent.md",
            model="qwen4-35b-a3b-q8-0",
            is_active=True,
            extra={"hli_url": "http://127.0.0.1:19446"},
        ),
        GlobalConfig(authorized_id=1),
    )
    hli.config._hashi_runtime = SimpleNamespace()
    cap = SimpleNamespace(usable_input_tokens=1_000, provider="hli-api", model="qwen4-35b-a3b-q8-0")
    monkeypatch.setattr(hli, "capacity_profile_for", lambda _model: cap)

    payload = {
        "model": "qwen4-35b-a3b-q8-0",
        "messages": [
            {"role": "system", "content": "System contract."},
            {"role": "user", "content": "Old task " + ("x" * 10_000)},
            {"role": "assistant", "content": "Old reply " + ("y" * 10_000)},
            {"role": "user", "content": "Fresh task."},
        ],
    }
    first = await hli._prepare_payload_capacity(
        payload, request_id="req-retry-same", provider_calls=[],
    )
    second = await hli._prepare_payload_capacity(
        payload, request_id="req-retry-same", provider_calls=[],
    )
    assert first is not None
    assert second is not None
    assert len(second["messages"]) < len(payload["messages"])
    assert second["messages"][-1]["content"] == "Fresh task."


@pytest.mark.asyncio
async def test_local_tool_loop_limit_refuses_tool_dispatch_on_wrapup_round(tmp_path, monkeypatch):
    """PIT-04: Once LOCAL_MAX_TOOL_LOOPS is hit, wrap-up round strips tools and refuses any returned tool_calls."""
    import adapters.openrouter_api as or_mod
    from adapters.openrouter_api import _APIResult

    monkeypatch.setattr(or_mod, "LOCAL_MAX_TOOL_LOOPS", 2)

    hli = HLIAdapter(
        AgentConfig(
            name="spark_dev",
            engine="hli-api",
            workspace_dir=tmp_path,
            system_md=tmp_path / "agent.md",
            model="qwen4-35b-a3b-q8-0",
            is_active=True,
            extra={"hli_url": "http://127.0.0.1:19446"},
        ),
        GlobalConfig(authorized_id=1),
    )

    class _FakeTools:
        def get_tool_definitions(self, *args, **kwargs):
            return [
                {
                    "type": "function",
                    "function": {"name": "shell", "parameters": {"type": "object", "properties": {}}},
                }
            ]

    hli.tool_registry = _FakeTools()
    hli.client = object()
    seen_payloads: list[dict] = []
    dispatched_batches: list[list] = []

    async def fake_call_api(payload, *args, **kwargs):
        seen_payloads.append(dict(payload))
        call_no = len(seen_payloads)
        return _APIResult(
            text=f"attempt {call_no}",
            tool_calls=[
                {
                    "id": f"tc_{call_no}",
                    "type": "function",
                    "function": {"name": "shell", "arguments": "{}"},
                }
            ],
            finish_reason="tool_calls",
        )

    async def fake_run_tools(tool_calls, messages, on_stream_event=None, **kwargs):
        dispatched_batches.append(list(tool_calls))
        for tc in tool_calls:
            messages.append(
                {"role": "tool", "tool_call_id": tc["id"], "content": "ok"}
            )
        return []

    monkeypatch.setattr(hli, "_call_api_once", fake_call_api)
    monkeypatch.setattr(hli, "_run_tool_calls", fake_run_tools)

    resp = await hli.generate_response(
        prompt="Run until limit",
        request_id="req-loop-limit",
    )
    assert resp.is_success is True
    assert len(seen_payloads) == 3
    assert "tools" in seen_payloads[0]
    assert "tools" in seen_payloads[1]
    assert "tools" not in seen_payloads[2]
    # Round 3 returned tool_calls despite tools being removed, and execution refused dispatch.
    assert len(dispatched_batches) == 2


@pytest.mark.asyncio
async def test_local_periodic_self_check_nudge_and_150_turn_budget(tmp_path, monkeypatch):
    import adapters.openrouter_api as or_mod
    from adapters.openrouter_api import _APIResult

    assert or_mod.LOCAL_MAX_TOOL_LOOPS == 150
    assert or_mod.LOCAL_PERIODIC_SELF_CHECK_INTERVAL == 30
    monkeypatch.setattr(or_mod, "LOCAL_PERIODIC_SELF_CHECK_INTERVAL", 2)

    hli = HLIAdapter(
        AgentConfig(
            name="spark_dev",
            engine="hli-api",
            workspace_dir=tmp_path,
            system_md=tmp_path / "agent.md",
            model="qwen4-35b-a3b-q8-0",
            is_active=True,
            extra={"hli_url": "http://127.0.0.1:19446"},
        ),
        GlobalConfig(authorized_id=1),
    )

    class _FakeTools:
        def get_tool_definitions(self, *args, **kwargs):
            return [
                {
                    "type": "function",
                    "function": {"name": "file_read", "parameters": {"type": "object", "properties": {}}},
                }
            ]

    hli.tool_registry = _FakeTools()
    hli.client = object()
    seen_messages: list[list[dict]] = []
    # Include a non-tool empty-response recovery round (call 2) so loop_idx diverges
    # from tool_loop_count, and alternate tool types (file_read, shell, text_replace,
    # shell) to prove neither recovery rounds nor tool alternation skip the nudge.
    round_plan = ("file_read", None, "shell", "text_replace", "shell")

    async def fake_call_api(payload, *args, **kwargs):
        seen_messages.append([dict(m) for m in payload.get("messages") or []])
        call_no = len(seen_messages)
        if call_no <= len(round_plan):
            tool_name = round_plan[call_no - 1]
            if tool_name is None:
                return _APIResult(text="", tool_calls=[], finish_reason="stop")
            return _APIResult(
                text="",
                tool_calls=[
                    {
                        "id": f"tc_{call_no}",
                        "type": "function",
                        "function": {"name": tool_name, "arguments": "{}"},
                    }
                ],
                finish_reason="tool_calls",
            )
        return _APIResult(text="done", tool_calls=[], finish_reason="stop")

    async def fake_run_tools(tool_calls, messages, on_stream_event=None, **kwargs):
        for tc in tool_calls:
            messages.append({"role": "tool", "tool_call_id": tc["id"], "content": "ok"})
        return []

    monkeypatch.setattr(hli, "_call_api_once", fake_call_api)
    monkeypatch.setattr(hli, "_run_tool_calls", fake_run_tools)

    resp = await hli.generate_response(prompt="Investigate issue", request_id="req-periodic-nudge")
    assert resp.is_success is True
    assert len(seen_messages) == 6
    # After call 1 (tool_loop_count=1) and call 2 (non-tool recovery, tool_loop_count=1): no nudge yet.
    assert not any(
        m.get("role") == "user" and "tool rounds completed." in str(m.get("content", ""))
        for m in seen_messages[2]
    )
    # After call 3 (loop_idx=2, tool_loop_count=2): first periodic self-check fires despite recovery round.
    nudge_after_2 = [
        m["content"] for m in seen_messages[3]
        if m.get("role") == "user" and "tool rounds completed." in str(m.get("content", ""))
    ]
    assert len(nudge_after_2) == 1
    assert "2 tool rounds completed." in nudge_after_2[0]
    # After call 5 (loop_idx=4, tool_loop_count=4): second periodic self-check fires.
    nudge_after_4 = [
        m["content"] for m in seen_messages[5]
        if m.get("role") == "user" and "tool rounds completed." in str(m.get("content", ""))
    ]
    assert len(nudge_after_4) == 2
    assert "4 tool rounds completed." in nudge_after_4[1]


@pytest.mark.asyncio
async def test_hli_prepare_payload_capacity_rebuilds_from_compacted_history_on_retry(tmp_path, monkeypatch):
    """PIT-10: After LLM Compact succeeds, retrying the same payload rebuilds from compacted history without re-running Compact."""
    from types import SimpleNamespace
    from unittest.mock import patch

    calls: list[dict] = []

    class FakeCoordinator:
        async def compact(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(changed=True)

    hli = HLIAdapter(
        AgentConfig(
            name="spark_dev",
            engine="hli-api",
            workspace_dir=tmp_path,
            system_md=tmp_path / "agent.md",
            model="qwen4-35b-a3b-q8-0",
            is_active=True,
            extra={"hli_url": "http://127.0.0.1:19446"},
        ),
        GlobalConfig(authorized_id=1),
    )
    hli.config._hashi_runtime = SimpleNamespace(
        _context_compaction_coordinator=FakeCoordinator(),
        managed_history_text=lambda: "compact capsule.",
    )
    cap = SimpleNamespace(usable_input_tokens=1_000, provider="hli-api", model="qwen4-35b-a3b-q8-0")
    monkeypatch.setattr(hli, "capacity_profile_for", lambda _model: cap)

    payload = {
        "model": "qwen4-35b-a3b-q8-0",
        "messages": [
            {"role": "system", "content": "System contract.\n\n## Managed History\n" + ("raw " * 5_000)},
            {"role": "user", "content": "Current single-turn question."},
        ],
    }
    compacted_payload = {
        "model": "qwen4-35b-a3b-q8-0",
        "messages": [
            {"role": "system", "content": "System contract.\n\n## Managed History\ncompact capsule."},
            {"role": "user", "content": "Current single-turn question."},
        ],
    }
    monkeypatch.setattr(hli, "_rebuild_payload_after_compact", lambda _p, _rt: dict(compacted_payload))

    with patch("orchestrator.context_compaction.coordinator_for", return_value=FakeCoordinator()):
        first = await hli._prepare_payload_capacity(
            payload, request_id="req-compact-retry", provider_calls=[],
        )
        second = await hli._prepare_payload_capacity(
            payload, request_id="req-compact-retry", provider_calls=[],
        )

    assert len(calls) == 1
    assert first is not None and "compact capsule." in first["messages"][0]["content"]
    assert second is not None and "compact capsule." in second["messages"][0]["content"]


@pytest.mark.asyncio
async def test_hli_prepare_payload_capacity_rebuilds_then_trims_on_retry(tmp_path, monkeypatch):
    """PIT-10: When rebuilt compacted payload still exceeds budget, retry keeps rebuilt and trims it too."""
    from types import SimpleNamespace
    from unittest.mock import patch
    from adapters.hli_api import _HLI_OMITTED_HISTORY_MARKER, _hli_native_estimate

    calls: list[dict] = []

    class FakeCoordinator:
        async def compact(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(changed=True)

    hli = HLIAdapter(
        AgentConfig(
            name="spark_dev",
            engine="hli-api",
            workspace_dir=tmp_path,
            system_md=tmp_path / "agent.md",
            model="qwen4-35b-a3b-q8-0",
            is_active=True,
            extra={"hli_url": "http://127.0.0.1:19446"},
        ),
        GlobalConfig(authorized_id=1),
    )
    hli.config._hashi_runtime = SimpleNamespace(
        _context_compaction_coordinator=FakeCoordinator(),
        managed_history_text=lambda: "compact capsule.",
    )
    cap = SimpleNamespace(usable_input_tokens=1_200, provider="hli-api", model="qwen4-35b-a3b-q8-0")
    monkeypatch.setattr(hli, "capacity_profile_for", lambda _model: cap)

    payload = {
        "model": "qwen4-35b-a3b-q8-0",
        "messages": [
            {"role": "system", "content": "System contract.\n\n## Managed History\n" + ("raw " * 20_000)},
            {"role": "user", "content": "Old turn " + ("a" * 8_000)},
            {"role": "assistant", "content": "Old answer " + ("b" * 8_000)},
            {"role": "user", "content": "Current active task."},
        ],
    }
    rebuilt_still_over = {
        "model": "qwen4-35b-a3b-q8-0",
        "messages": [
            {"role": "system", "content": "System contract.\n\n## Managed History\ncompact capsule."},
            {"role": "user", "content": "Old turn " + ("a" * 8_000)},
            {"role": "assistant", "content": "Old answer " + ("b" * 8_000)},
            {"role": "user", "content": "Current active task."},
        ],
    }
    monkeypatch.setattr(
        hli,
        "_rebuild_payload_after_compact",
        lambda _p, _rt: {"model": rebuilt_still_over["model"], "messages": [dict(m) for m in rebuilt_still_over["messages"]]},
    )

    with patch("orchestrator.context_compaction.coordinator_for", return_value=FakeCoordinator()):
        first = await hli._prepare_payload_capacity(
            payload, request_id="req-rebuild-trim-retry", provider_calls=[],
        )
        second = await hli._prepare_payload_capacity(
            payload, request_id="req-rebuild-trim-retry", provider_calls=[],
        )

    assert len(calls) == 1
    for res in (first, second):
        assert res is not None
        assert "compact capsule." in res["messages"][0]["content"]
        assert any(_HLI_OMITTED_HISTORY_MARKER in str(m.get("content") or "") for m in res["messages"])
        assert res["messages"][-1]["content"] == "Current active task."
        assert _hli_native_estimate(hli._payload_serialization(res)) <= 1_200
