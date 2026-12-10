"""An incomplete runtime qualification must never become a sticky denial."""
from __future__ import annotations

import pytest

from orchestrator.live_runtime_protection import LiveRuntimePolicy, policy_cache_key
from tests.test_scoped_search import registry_for


def _seed_cache(registry, *, protection_complete, core_pid=None):
    context = registry._effective_audit_context()
    owner = getattr(context.get("_runtime"), "orchestrator", None)
    key = policy_cache_key(
        context.get("global_config"),
        context.get("live_runtime_prefix"),
        core_runtime=getattr(owner, "core_runtime_fingerprint", None),
    )
    registry._live_runtime_policy_cache = LiveRuntimePolicy(
        code_root=registry.workspace_dir,
        bridge_home=registry.workspace_dir,
        runtime_roots=(),
        protected_write_paths=(),
        protected_read_paths=(),
        service_targets=(),
        core_pid=core_pid,
        policy_path=registry.workspace_dir / "policy.json",
        protection_complete=protection_complete,
    )
    registry._live_runtime_policy_cache_key = key
    return registry._live_runtime_policy_cache


@pytest.mark.asyncio
async def test_an_incomplete_cached_qualification_is_measured_again(tmp_path):
    registry, _repo, _home = registry_for(tmp_path)
    seeded = _seed_cache(registry, protection_complete=False, core_pid=424242)
    target = registry.workspace_dir / "harmless.txt"

    denial = registry._check_live_runtime_gate(
        "file_write",
        {"path": str(target), "content": "never executed"},
        tool_call_id="selfheal-incomplete",
    )

    assert denial is None
    assert registry._live_runtime_policy_cache is not seeded


@pytest.mark.asyncio
async def test_a_complete_cached_qualification_is_still_reused(tmp_path):
    registry, _repo, _home = registry_for(tmp_path)
    seeded = _seed_cache(registry, protection_complete=True, core_pid=424242)
    target = registry.workspace_dir / "harmless.txt"

    denial = registry._check_live_runtime_gate(
        "file_write",
        {"path": str(target), "content": "never executed"},
        tool_call_id="cached-complete",
    )

    assert denial is None
    assert registry._live_runtime_policy_cache is seeded
