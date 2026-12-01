"""Self-scope heartbeat cancellation: normal vs restricted, and its fences."""
from __future__ import annotations

import json
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp.test_utils import TestServer

from orchestrator.scheduler_self_scope import (
    SelfScopeDeleteLimiter,
    resolve_policy,
    self_scope_applies,
)
from orchestrator.skill_manager import SkillManager
from orchestrator.workbench_api import WorkbenchApiServer
from tests.test_scheduler_run_authorization import active_run, credential, setup_personal
from tests.test_workbench_scheduler_api import _FakeRuntime
from tools.registry import ToolRegistry

MOMO_HEARTBEAT = "ci_watch_wb_496"
OWNED_CRON = "momo-daily"
OTHER_HEARTBEAT = "lily-loop-1"


def _task(job_id: str, agent: str, **extra) -> dict:
    job = {
        "id": job_id,
        "agent": agent,
        "enabled": True,
        "interval_seconds": 1200,
        "prompt": "poll the CI run and stop when it finishes",
    }
    job.update(extra)
    return job


#: The provenance the Agent tool gateway writes.  Only tasks carrying it may be
#: closed by the Agent itself.
SELF_CREATED = {"created_via": "agent_tool_gateway"}
OPERATOR_CREATED = {"created_via": "management"}


def _server(tmp_path, *, momo_heartbeat=None):
    tasks_path = tmp_path / "tasks.json"
    tasks_path.write_text(
        json.dumps(
            {
                "crons": [{"id": OWNED_CRON, "agent": "momo", "enabled": True, "schedule": "0 9 * * *",
                           "prompt": "send report"}],
                "heartbeats": [
                    momo_heartbeat or _task(MOMO_HEARTBEAT, "momo", **SELF_CREATED),
                    _task(OTHER_HEARTBEAT, "lily", **SELF_CREATED),
                ],
                "nudges": [],
            }
        ),
        encoding="utf-8",
    )
    workspace = tmp_path / "workspaces" / "momo"
    workspace.mkdir(parents=True)
    manager = SkillManager(tmp_path, tasks_path)
    runtime = _FakeRuntime(workspace, manager)
    scheduler = SimpleNamespace(
        state={"crons": {}, "heartbeats": {}, "nudges": {}, "recovery_batches": {}},
    )
    config_path = tmp_path / "agents.json"
    config_path.write_text(
        json.dumps({"global": {}, "agents": [{"name": "momo"}]}), encoding="utf-8"
    )
    global_config = SimpleNamespace(
        bridge_home=tmp_path,
        project_root=tmp_path,
        deployment_profile="personal",
        instance_id="HASHI1",
        persistent_session_v1=True,
    )
    server = WorkbenchApiServer(
        config_path=config_path,
        global_config=global_config,
        orchestrator=SimpleNamespace(runtimes=[runtime], scheduler=scheduler),
    )
    server.admin_token = "fixture-owner-key"
    setup_personal(server, runtime)
    return server, runtime


def _set_agent_policy(runtime, mode) -> None:
    runtime.config = SimpleNamespace(privacy_level=0, extra={"scheduler": {"self_heartbeat_cancel": mode}})


def _set_instance_policy(server, mode) -> None:
    server.global_config.scheduler = {"self_heartbeat_cancel": mode}


def _approval_count(server) -> int:
    with server.session_store._connection() as connection:
        return connection.execute("SELECT COUNT(*) AS n FROM run_approvals").fetchone()["n"]


class _AuditCapture:
    def __init__(self) -> None:
        self.events = []

    def append(self, event) -> None:
        self.events.append(event)


async def _delete_through_tool(server, runtime, tmp_path, *, kind, job_id, marker=True, binding=None):
    """Exercise the real Agent path: tool -> status -> authenticated DELETE.

    ``marker=False`` sends exactly what an Agent would send when closing its own
    heartbeat: no ``authorization`` argument at all.
    """
    binding = binding or active_run(server)
    async with TestServer(server.app) as upstream:
        url = str(upstream.make_url("")).rstrip("/")
        registry = ToolRegistry(
            allowed_tools=["hashi_scheduler_status", "hashi_scheduler_delete"],
            access_root=tmp_path,
            workspace_dir=runtime.workspace_dir,
            secrets={"workbench_admin_token": server.admin_token},
            audit_context={
                "agent_name": "momo",
                "global_config": server.global_config,
                "request_id": binding["request_id"],
                "hashi_run_id": binding["run_id"],
                "hashi_fencing_token": binding["fencing_token"],
                "workbench_api_base_url": url,
            },
        )
        arguments = {"job_id": job_id, "kind": kind}
        if marker:
            arguments["authorization"] = "explicit_user_authorization"
        return await registry.execute("hashi_scheduler_delete", arguments)


def test_policy_resolution_prefers_agent_then_instance_then_default():
    assert resolve_policy(agent_extra=None, instance_scheduler=None) == ("normal", "default")
    assert resolve_policy(agent_extra={}, instance_scheduler={}) == ("normal", "default")
    assert resolve_policy(
        agent_extra=None, instance_scheduler={"self_heartbeat_cancel": "restricted"}
    ) == ("restricted", "instance")
    assert resolve_policy(
        agent_extra={"scheduler": {"self_heartbeat_cancel": "restricted"}},
        instance_scheduler={"self_heartbeat_cancel": "normal"},
    ) == ("restricted", "agent")
    # An unreadable value can only narrow the behaviour, never widen it.
    assert resolve_policy(
        agent_extra={"scheduler": {"self_heartbeat_cancel": "maybe"}},
        instance_scheduler=None,
    ) == ("restricted", "agent_invalid")
    assert resolve_policy(
        agent_extra=None, instance_scheduler={"self_heartbeat_cancel": 1}
    ) == ("restricted", "instance_invalid")


def test_self_scope_only_covers_an_exact_heartbeat_owner_match():
    own = {"kind": "heartbeat", "caller_agent": "momo", "job_owner": "momo", "mode": "normal",
           "created_via": "agent_tool_gateway"}
    assert self_scope_applies(**own)
    assert self_scope_applies(**{**own, "kind": "HEARTBEAT", "caller_agent": "Momo"})
    assert not self_scope_applies(**{**own, "job_owner": "lily"})
    assert not self_scope_applies(**{**own, "kind": "cron"})
    assert not self_scope_applies(**{**own, "kind": "nudge"})
    assert not self_scope_applies(**{**own, "mode": "restricted"})
    assert not self_scope_applies(**{**own, "caller_agent": "", "job_owner": ""})
    # Provenance is what separates "the Agent made this" from "an operator made
    # this for the Agent"; the owner field alone is identical in both cases.
    assert not self_scope_applies(**{**own, "created_via": "management"})
    assert not self_scope_applies(**{**own, "created_via": ""})
    assert not self_scope_applies(kind="heartbeat", caller_agent="momo", job_owner="momo", mode="normal")


def test_rate_limiter_is_bounded_by_window_and_key_count():
    now = {"t": 0.0}
    limiter = SelfScopeDeleteLimiter(limit=2, window_seconds=60.0, max_keys=4, clock=lambda: now["t"])
    assert limiter.allow("momo", "heartbeat", "job-a")
    assert limiter.allow("momo", "heartbeat", "job-a")
    assert not limiter.allow("momo", "heartbeat", "job-a")
    now["t"] = 61.0
    assert limiter.allow("momo", "heartbeat", "job-a")
    for index in range(10):
        limiter.allow("momo", "heartbeat", f"job-{index}")
    assert len(limiter._events) <= 4


@pytest.mark.asyncio
async def test_normal_mode_closes_the_agents_own_heartbeat_without_an_owner_decision(tmp_path):
    server, runtime = _server(tmp_path)
    audit = _AuditCapture()
    server.audit_writer = audit
    assert _approval_count(server) == 0

    # No authorization marker and no human confirmation: this is the
    # self-service contract the card asks for.
    result = await _delete_through_tool(
        server, runtime, tmp_path, kind="heartbeat", job_id=MOMO_HEARTBEAT, marker=False
    )

    assert not result.is_error, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["self_scope"] is True
    assert payload["policy_source"] == "default:normal"
    assert runtime.skill_manager.get_job("heartbeat", MOMO_HEARTBEAT) is None
    # No PAO decision was requested at all.
    assert _approval_count(server) == 0
    assert runtime.skill_manager.get_job("heartbeat", OTHER_HEARTBEAT) is not None

    recorded = [event for event in audit.events if event.status == "self_scope_allowed"]
    assert len(recorded) == 1
    assert recorded[0].event_type == "scheduler"
    assert recorded[0].action == "scheduler_job_delete"
    assert recorded[0].actor_id == "momo"
    assert recorded[0].context["self_scope"] is True
    assert recorded[0].context["policy_source"] == "default:normal"
    assert recorded[0].context["expected_revision"]
    assert recorded[0].context["run_id"]


@pytest.mark.asyncio
async def test_an_operator_created_heartbeat_keeps_the_owner_decision(tmp_path):
    """The persisted owner field cannot prove who wrote the task."""

    server, runtime = _server(
        tmp_path, momo_heartbeat=_task(MOMO_HEARTBEAT, "momo", **OPERATOR_CREATED)
    )

    result = await _delete_through_tool(
        server, runtime, tmp_path, kind="heartbeat", job_id=MOMO_HEARTBEAT, marker=False
    )

    assert result.is_error, result.output
    # A task the Agent may not close by itself needs the per-call user marker
    # before an owner decision is even considered.
    assert "explicit_confirmation_required" in result.output
    assert runtime.skill_manager.get_job("heartbeat", MOMO_HEARTBEAT) is not None
    assert _approval_count(server) == 0


@pytest.mark.asyncio
async def test_operator_created_heartbeat_with_the_marker_reaches_the_owner_decision(tmp_path):
    server, runtime = _server(
        tmp_path, momo_heartbeat=_task(MOMO_HEARTBEAT, "momo", **OPERATOR_CREATED)
    )

    result = await _delete_through_tool(
        server, runtime, tmp_path, kind="heartbeat", job_id=MOMO_HEARTBEAT
    )

    assert result.is_error, result.output
    assert "approval_required" in result.output
    assert runtime.skill_manager.get_job("heartbeat", MOMO_HEARTBEAT) is not None
    assert _approval_count(server) == 1


@pytest.mark.asyncio
async def test_a_heartbeat_without_provenance_keeps_the_owner_decision(tmp_path):
    """Tasks persisted before the marker existed are never treated as self-created."""

    server, runtime = _server(tmp_path, momo_heartbeat=_task(MOMO_HEARTBEAT, "momo"))

    result = await _delete_through_tool(server, runtime, tmp_path, kind="heartbeat", job_id=MOMO_HEARTBEAT)

    assert result.is_error, result.output
    assert "approval_required" in result.output
    assert runtime.skill_manager.get_job("heartbeat", MOMO_HEARTBEAT) is not None


@pytest.mark.asyncio
async def test_cron_without_the_marker_is_refused_as_a_missing_confirmation(tmp_path):
    """A policy refusal and a validation failure must not share one error."""

    server, runtime = _server(tmp_path)

    result = await _delete_through_tool(server, runtime, tmp_path, kind="cron", job_id=OWNED_CRON, marker=False)

    assert result.is_error, result.output
    assert "explicit_confirmation_required" in result.output
    assert "approval_required" not in result.output
    assert runtime.skill_manager.get_job("cron", OWNED_CRON) is not None


def test_creation_provenance_records_who_wrote_the_definitions(tmp_path):
    """The Agent tool gateway and the management API write different provenance."""

    manager = SkillManager(tmp_path, tmp_path / "tasks.json")

    agent_job = manager.upsert_heartbeat_job(
        task_id="agent-made", agent_name="momo", interval_seconds=60, prompt="poll",
        created_via="agent_tool_gateway",
    )
    operator_job = manager.upsert_heartbeat_job(
        task_id="operator-made", agent_name="momo", interval_seconds=60, prompt="poll",
        created_via="management",
    )

    assert agent_job["created_via"] == "agent_tool_gateway"
    assert operator_job["created_via"] == "management"

    # An operator taking the task over resets the self-scope eligibility.
    manager.upsert_heartbeat_job(
        task_id="agent-made", agent_name="momo", interval_seconds=60, prompt="poll",
        created_via="management",
    )
    assert manager.get_job("heartbeat", "agent-made")["created_via"] == "management"


@pytest.mark.asyncio
async def test_restricted_mode_still_requires_the_owner_decision(tmp_path):
    server, runtime = _server(tmp_path)
    _set_agent_policy(runtime, "restricted")

    result = await _delete_through_tool(server, runtime, tmp_path, kind="heartbeat", job_id=MOMO_HEARTBEAT)

    assert result.is_error, result.output
    assert "approval_required" in result.output
    assert runtime.skill_manager.get_job("heartbeat", MOMO_HEARTBEAT) is not None
    assert _approval_count(server) == 1


@pytest.mark.asyncio
async def test_instance_policy_can_lock_down_the_whole_instance(tmp_path):
    server, runtime = _server(tmp_path)
    _set_instance_policy(server, "restricted")

    result = await _delete_through_tool(server, runtime, tmp_path, kind="heartbeat", job_id=MOMO_HEARTBEAT)

    assert result.is_error, result.output
    assert "approval_required" in result.output
    assert runtime.skill_manager.get_job("heartbeat", MOMO_HEARTBEAT) is not None


@pytest.mark.asyncio
async def test_another_agents_heartbeat_is_never_self_scope(tmp_path):
    server, runtime = _server(tmp_path)

    result = await _delete_through_tool(
        server, runtime, tmp_path, kind="heartbeat", job_id=OTHER_HEARTBEAT
    )

    assert result.is_error, result.output
    # The tool reads the authoritative snapshot first, so the refusal is the
    # 404 "not this Agent's task" rather than an owner decision.
    assert "404" in result.output
    assert "not found" in result.output
    assert "approval_required" not in result.output
    assert runtime.skill_manager.get_job("heartbeat", OTHER_HEARTBEAT) is not None
    assert _approval_count(server) == 0


@pytest.mark.asyncio
async def test_cron_is_never_self_scope_even_under_normal(tmp_path):
    server, runtime = _server(tmp_path)

    result = await _delete_through_tool(server, runtime, tmp_path, kind="cron", job_id=OWNED_CRON)

    assert result.is_error, result.output
    assert "approval_required" in result.output
    assert runtime.skill_manager.get_job("cron", OWNED_CRON) is not None


@pytest.mark.asyncio
async def test_stale_snapshot_reports_a_revision_mismatch_not_a_policy_refusal(tmp_path):
    server, runtime = _server(tmp_path)
    binding = active_run(server)
    async with TestServer(server.app) as upstream:
        url = str(upstream.make_url("")).rstrip("/")
        token = credential(server, url, binding)
        async with aiohttp.ClientSession() as client:
            async with client.delete(
                url + f"/api/agents/momo/scheduler/jobs/{MOMO_HEARTBEAT}",
                json={
                    "kind": "heartbeat",
                    "authorization": "explicit_user_authorization",
                    "expected_revision": "0" * 64,
                },
                headers={"X-Hashi-Scheduler-Token": token},
            ) as response:
                assert response.status == 409
                payload = await response.json()
    assert payload["error_code"] == "revision_mismatch"
    assert runtime.skill_manager.get_job("heartbeat", MOMO_HEARTBEAT) is not None
    assert _approval_count(server) == 0


@pytest.mark.asyncio
async def test_self_scope_loop_is_rate_limited_and_keeps_the_job(tmp_path):
    server, runtime = _server(tmp_path)
    for _ in range(6):
        assert server._scheduler_self_scope_limiter.allow("momo", "heartbeat", MOMO_HEARTBEAT)

    result = await _delete_through_tool(server, runtime, tmp_path, kind="heartbeat", job_id=MOMO_HEARTBEAT)

    assert result.is_error, result.output
    assert "self_scope_rate_limited" in result.output
    assert runtime.skill_manager.get_job("heartbeat", MOMO_HEARTBEAT) is not None


@pytest.mark.asyncio
async def test_self_scope_still_holds_the_active_run_fence(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from orchestrator.session_store import StaleFencingToken

    server, runtime = _server(tmp_path)

    @contextmanager
    def stale_run_fence(**_claims):
        raise StaleFencingToken("the Run is no longer active")
        yield  # pragma: no cover - the fence never opens

    monkeypatch.setattr(server.session_store, "hold_active_run", stale_run_fence)

    result = await _delete_through_tool(server, runtime, tmp_path, kind="heartbeat", job_id=MOMO_HEARTBEAT)

    # The stub above also fails the request-time binding lookup, so the call is
    # refused before any deletion; either way the task survives and no owner
    # decision was invented.
    assert result.is_error, result.output
    assert runtime.skill_manager.get_job("heartbeat", MOMO_HEARTBEAT) is not None
    assert _approval_count(server) == 0


async def _upsert_through_tool(server, runtime, tmp_path, *, binding, job_id, prompt="poll the CI run"):
    """Rewrite an existing heartbeat as the Agent tool gateway would.

    This is the laundering path under review: the Agent re-sends the definition
    of a task it did not create.  Only the first write may record provenance.
    """
    async with TestServer(server.app) as upstream:
        url = str(upstream.make_url("")).rstrip("/")
        registry = ToolRegistry(
            allowed_tools=[
                "hashi_scheduler_status",
                "hashi_scheduler_delete",
                "hashi_scheduler_create",
            ],
            access_root=tmp_path,
            workspace_dir=runtime.workspace_dir,
            secrets={"workbench_admin_token": server.admin_token},
            audit_context={
                "agent_name": "momo",
                "global_config": server.global_config,
                "request_id": binding["request_id"],
                "hashi_run_id": binding["run_id"],
                "hashi_fencing_token": binding["fencing_token"],
                "workbench_api_base_url": url,
            },
        )
        return await registry.execute(
            "hashi_scheduler_create",
            {
                "kind": "heartbeat",
                "task_id": job_id,
                "interval_seconds": 600,
                "prompt": prompt,
            },
        )


def test_an_update_cannot_award_self_created_provenance(tmp_path):
    """Provenance is recorded on creation; a rewrite may revoke it, never grant it."""

    manager = SkillManager(tmp_path, tmp_path / "tasks.json")

    manager.upsert_heartbeat_job(
        task_id="operator-made", agent_name="momo", interval_seconds=60, prompt="poll",
        created_via="management",
    )
    manager.upsert_heartbeat_job(
        task_id="operator-made", agent_name="momo", interval_seconds=120, prompt="poll again",
        created_via="agent_tool_gateway",
    )
    operator_job = manager.get_job("heartbeat", "operator-made")
    assert operator_job["created_via"] == "management"
    # The definition itself still updates; only the provenance is frozen.
    assert operator_job["interval_seconds"] == 120

    manager.upsert_heartbeat_job(
        task_id="legacy-made", agent_name="momo", interval_seconds=60, prompt="poll",
    )
    manager.upsert_heartbeat_job(
        task_id="legacy-made", agent_name="momo", interval_seconds=120, prompt="poll again",
        created_via="agent_tool_gateway",
    )
    assert "created_via" not in manager.get_job("heartbeat", "legacy-made")

    # An Agent redefining its own heartbeat keeps the eligibility it already had.
    manager.upsert_heartbeat_job(
        task_id="agent-made", agent_name="momo", interval_seconds=60, prompt="poll",
        created_via="agent_tool_gateway",
    )
    manager.upsert_heartbeat_job(
        task_id="agent-made", agent_name="momo", interval_seconds=120, prompt="poll again",
        created_via="agent_tool_gateway",
    )
    assert manager.get_job("heartbeat", "agent-made")["created_via"] == "agent_tool_gateway"


@pytest.mark.asyncio
async def test_an_agent_rewrite_of_an_operator_heartbeat_still_needs_the_owner_decision(tmp_path):
    """Re-defining an operator heartbeat must not turn it into a self-service one."""

    server, runtime = _server(
        tmp_path, momo_heartbeat=_task(MOMO_HEARTBEAT, "momo", **OPERATOR_CREATED)
    )
    binding = active_run(server)

    written = await _upsert_through_tool(
        server, runtime, tmp_path, binding=binding, job_id=MOMO_HEARTBEAT
    )
    assert not written.is_error, written.output
    job = runtime.skill_manager.get_job("heartbeat", MOMO_HEARTBEAT)
    assert job["created_via"] == "management"
    assert job["interval_seconds"] == 600

    result = await _delete_through_tool(
        server, runtime, tmp_path, kind="heartbeat", job_id=MOMO_HEARTBEAT,
        marker=False, binding=binding,
    )

    assert result.is_error, result.output
    assert "explicit_confirmation_required" in result.output
    assert runtime.skill_manager.get_job("heartbeat", MOMO_HEARTBEAT) is not None
    assert _approval_count(server) == 0


@pytest.mark.asyncio
async def test_an_agent_rewrite_of_a_heartbeat_without_provenance_still_needs_approval(tmp_path):
    """A task persisted before the marker existed never becomes self-service."""

    server, runtime = _server(tmp_path, momo_heartbeat=_task(MOMO_HEARTBEAT, "momo"))
    binding = active_run(server)

    written = await _upsert_through_tool(
        server, runtime, tmp_path, binding=binding, job_id=MOMO_HEARTBEAT
    )
    assert not written.is_error, written.output
    assert "created_via" not in runtime.skill_manager.get_job("heartbeat", MOMO_HEARTBEAT)

    result = await _delete_through_tool(
        server, runtime, tmp_path, kind="heartbeat", job_id=MOMO_HEARTBEAT, binding=binding
    )

    assert result.is_error, result.output
    assert "approval_required" in result.output
    assert runtime.skill_manager.get_job("heartbeat", MOMO_HEARTBEAT) is not None
    assert _approval_count(server) == 1

# HASHI-Fingerprint: hfp_970806f18007468d8e38eed679107ee1
