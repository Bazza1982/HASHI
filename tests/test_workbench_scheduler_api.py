from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestServer

from orchestrator.flexible_backend_manager import FlexibleBackendManager
from orchestrator.skill_manager import SkillManager
from orchestrator.workbench_api import WorkbenchApiServer


@pytest.mark.asyncio
@pytest.mark.parametrize("status,payload,reason", [
    (401, {"ok": False, "error_code": "not_authenticated"}, "not_authenticated"),
    (409, {"ok": False, "error_code": "job_changed", "message": "Refresh the changed task."}, "job_changed"),
    (503, {"ok": False, "error_code": "worker_unavailable", "error": "Worker is restarting."}, "worker_unavailable"),
    (400, {"ok": False, "error": "kind must be cron, heartbeat, or nudge"}, "kind must be cron"),
])
async def test_scheduler_tool_keeps_real_http_rejection_reason(tmp_path, status, payload, reason):
    from aiohttp import web
    from tools.hashi_scheduler import execute_hashi_scheduler_tool

    calls = []
    async def reject(request):
        calls.append((request.method, request.path))
        return web.json_response(payload, status=status)

    app = web.Application()
    app.router.add_get("/api/agents/momo/scheduler/jobs", reject)
    async with TestServer(app) as upstream:
        result = await execute_hashi_scheduler_tool(
            "hashi_scheduler_list", {},
            audit_context={"agent_name": "momo", "workbench_api_base_url": str(upstream.make_url("/")).rstrip("/")},
        )
    assert result.startswith("Error:")
    assert reason in result and str(status) in result
    if "message" in payload:
        assert payload["message"] in result
    if "error" in payload:
        assert payload["error"] in result
    assert calls == [("GET", "/api/agents/momo/scheduler/jobs")]


@pytest.mark.asyncio
@pytest.mark.parametrize("via_gateway", [False, True])
async def test_scheduler_tool_preserves_exact_owner_approval_and_never_self_approves(tmp_path, via_gateway):
    import aiohttp
    import re
    from tools.gateway.context import load_gateway_context, write_gateway_context
    from tools.registry import ToolRegistry
    from tests.test_scheduler_run_authorization import active_run, setup_personal

    server, runtime = _server(tmp_path, persistent_session_v1=True)
    setup_personal(server, runtime)
    binding = active_run(server)
    arguments = {"kind": "cron", "job_id": "daily-report",
                 "authorization": "explicit_user_authorization"}
    async with TestServer(server.app) as upstream, aiohttp.ClientSession() as client:
        base = str(upstream.make_url("")).rstrip("/")
        registry = ToolRegistry(
            allowed_tools=["hashi_scheduler_rerun"], access_root=tmp_path,
            workspace_dir=runtime.workspace_dir, secrets={"workbench_admin_token": server.admin_token},
            audit_context={"agent_name": "momo", "global_config": server.global_config,
                           "instance_id": server.global_config.instance_id,
                           "request_id": binding["request_id"], "hashi_run_id": binding["run_id"],
                           "hashi_fencing_token": binding["fencing_token"], "workbench_api_base_url": base},
        )
        if via_gateway:
            gateway_path = tmp_path / "gateway.json"
            write_gateway_context(registry, gateway_path, backend="codex", workbench_api_base_url=base)
            assert server.admin_token not in gateway_path.read_text(encoding="utf-8")
            registry = load_gateway_context(gateway_path).build_registry()

        async def rerun():
            result = await registry.execute("hashi_scheduler_rerun", arguments)
            assert result.is_error == result.output.startswith("Error:")
            return result.output

        first = await rerun()
        assert first.startswith("Error:") and "approval_required" in first
        match = re.search(r"approval_[0-9a-f]{32}", first)
        assert match, first
        approval_id = match.group()
        assert f"/api/v1/approvals/{approval_id}" in first
        assert "pending" in first and "activity.scheduler.run" in first
        assert "daily-report" in first and "momo" in first
        assert not runtime.reruns

        again = await rerun()
        assert approval_id in again and not runtime.reruns
        async with client.post(base + "/api/v1/approvals/" + approval_id,
                               json={"decision": "approved"},
                               headers={"X-Workbench-Token": server.admin_token}) as response:
            assert response.status == 200, await response.text()
        accepted = json.loads(await rerun())
        assert accepted["ok"] is True and len(runtime.reruns) == 1
        consumed = await rerun()
        assert "approval_required" in consumed and "consumed" in consumed
        assert len(runtime.reruns) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("tampered", ["path", "state", "scope"])
async def test_scheduler_tool_omits_malformed_owner_approval_metadata(tampered):
    from aiohttp import web
    from tools.hashi_scheduler import execute_hashi_scheduler_tool

    approval_id = "approval_" + "a" * 32
    payload = {
        "ok": False, "error_code": "approval_required", "message": "Owner decision required.",
        "decision_path": f"/api/v1/approvals/{approval_id}",
        "approval": {"approval_id": approval_id, "state": "pending",
                     "scope": {"operation": "activity.scheduler.run", "agent_id": "momo",
                               "kind": "cron", "job_id": "daily-report"},
                     "owner_id": "private-owner-field"},
    }
    if tampered == "path":
        payload["decision_path"] = "https://untrusted.invalid/approve"
    elif tampered == "state":
        payload["approval"]["state"] = ["pending"]
    else:
        payload["approval"]["scope"]["operation"] = ["activity.scheduler.run"]

    async def reject(request):
        return web.json_response(payload, status=403)

    app = web.Application()
    app.router.add_post("/api/agents/momo/jobs/run", reject)
    async with TestServer(app) as upstream:
        result = await execute_hashi_scheduler_tool(
            "hashi_scheduler_rerun",
            {"kind": "cron", "job_id": "daily-report", "authorization": "explicit_user_authorization"},
            audit_context={"agent_name": "momo",
                           "workbench_api_base_url": str(upstream.make_url("/")).rstrip("/")},
        )
    assert result.startswith("Error:") and "approval_required" in result
    assert approval_id not in result and "untrusted.invalid" not in result
    assert "private-owner-field" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["hashi_scheduler_list", "hashi_scheduler_update"])
async def test_scheduler_transport_timeout_is_safe_and_never_replays(tool_name, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    from tools import hashi_scheduler

    request = AsyncMock(side_effect=asyncio.TimeoutError("private-url?token=private-secret"))
    monkeypatch.setattr(hashi_scheduler, "_request_json", request)
    result = await hashi_scheduler.execute_hashi_scheduler_tool(
        tool_name, {"job_id": "fixture-only"},
        audit_context={"agent_name": "momo", "workbench_api_base_url": "http://127.0.0.1:1"},
    )
    assert "timed out" in result and "scheduler_api_timeout" in result
    assert "private-" not in result
    if tool_name == "hashi_scheduler_update":
        assert "unconfirmed" in result
    assert request.await_count == 1



@pytest.mark.asyncio
@pytest.mark.parametrize("via_gateway", [False, True])
async def test_authenticated_scheduler_tool_deletes_only_owned_confirmed_job(tmp_path, via_gateway):
    import aiohttp
    from tools.registry import ToolRegistry
    from tools.gateway.context import write_gateway_context, load_gateway_context
    from tests.test_scheduler_run_authorization import active_run, credential, deletion_scope, setup_personal

    server, runtime = _server(tmp_path, persistent_session_v1=True)
    setup_personal(server, runtime)
    binding = active_run(server)
    scope = deletion_scope(runtime)
    async with TestServer(server.app) as upstream:
        url = str(upstream.make_url("")).rstrip("/")
        async with aiohttp.ClientSession() as client:
            async with client.delete(
                url + "/api/agents/momo/scheduler/jobs/daily-report",
                json={**scope, "authorization": "explicit_user_authorization"},
                headers={"X-Hashi-Scheduler-Token": credential(server, url, binding)},
            ) as response:
                assert response.status == 403
                pending = await response.json()
                assert pending["error_code"] == "approval_required"
                assert pending["approval"]["scope"] == scope
            # Only a genuine owner decision through the existing PAO endpoint grants approval.
            async with client.post(url + pending["decision_path"], json={"decision": "approved"},
                                   headers={"X-Workbench-Token": server.admin_token}) as response:
                assert response.status == 200, await response.text()
        registry = ToolRegistry(
            allowed_tools=["hashi_scheduler_status", "hashi_scheduler_delete"],
            access_root=tmp_path, workspace_dir=runtime.workspace_dir,
            secrets={"workbench_admin_token": server.admin_token},
            audit_context={"agent_name": "momo", "instance_id": server.global_config.instance_id,
                           "request_id": binding["request_id"], "global_config": server.global_config,
                           "hashi_run_id": binding["run_id"],
                           "hashi_fencing_token": binding["fencing_token"],
                           "workbench_api_base_url": url},
        )
        if via_gateway:
            path = tmp_path / "gateway.json"
            write_gateway_context(registry, path, backend="codex", workbench_api_base_url=url)
            assert server.admin_token not in path.read_text(encoding="utf-8")
            registry = load_gateway_context(path).build_registry()
        result = await registry.execute("hashi_scheduler_delete", {
            "job_id": "daily-report", "kind": "cron",
            "authorization": "explicit_user_authorization",
        })
        assert not result.is_error, result.output
        assert json.loads(result.output)["ok"] is True
        assert runtime.skill_manager.get_job("cron", "daily-report") is None
        assert runtime.skill_manager.get_job("cron", "other-agent")["agent"] == "lily"


@pytest.mark.asyncio
async def test_scheduler_scoped_credential_never_grants_owner_or_other_agent(tmp_path):
    import aiohttp
    from orchestrator.workbench_auth import issue_scheduler_tool_token
    from orchestrator.skill_manager import scheduler_job_deletion_revision

    from tests.test_scheduler_run_authorization import active_run, setup_personal
    server, runtime = _server(tmp_path)
    setup_personal(server, runtime)
    binding = active_run(server)
    job = runtime.skill_manager.get_job("cron", "daily-report")
    payload = {"kind": "cron", "expected_revision": scheduler_job_deletion_revision(job),
               "authorization": "explicit_user_authorization"}
    async with TestServer(server.app) as upstream:
        base = str(upstream.make_url("")).rstrip("/")
        def credential(**overrides):
            args = dict(instance_id=server.global_config.instance_id, agent_id="momo",
                        request_id=binding["request_id"], run_id=binding["run_id"],
                        fencing_token=binding["fencing_token"],
                        audience=base, tools=["hashi_scheduler_delete"])
            args.update(overrides)
            return issue_scheduler_tool_token(server.admin_token, **args)
        async with aiohttp.ClientSession() as client:
            for token in ("", credential(agent_id="lily"), credential(instance_id="HASHI9"),
                          credential(audience="http://127.0.0.1:1"), credential(tools=["hashi_scheduler_list"]),
                          credential(now=0), credential() + "tampered"):
                async with client.delete(base + "/api/agents/momo/scheduler/jobs/daily-report",
                                         json=payload, headers={"X-Hashi-Scheduler-Token": token}) as response:
                    assert response.status == 401
                assert runtime.skill_manager.get_job("cron", "daily-report") == job
            token = credential()
            # A valid tool credential cannot authenticate arbitrary owner APIs.
            async with client.get(base + "/api/v1/instance/identity",
                                  headers={"X-Hashi-Scheduler-Token": token}) as response:
                assert response.status == 401
            for body, expected in (({**payload, "authorization": ""}, 403),
                                   ({**payload, "expected_revision": "0" * 64}, 409)):
                async with client.delete(base + "/api/agents/momo/scheduler/jobs/daily-report",
                                         json=body, headers={"X-Hashi-Scheduler-Token": token}) as response:
                    assert response.status == expected
                assert runtime.skill_manager.get_job("cron", "daily-report") == job

class _FakeRequest:
    """Authenticated owner request fixture; unauthenticated cases use real HTTP."""
    def __init__(self, *, name="momo", batch_id=None, query=None, payload=None):
        self.headers = {"X-Workbench-Token": "fixture-owner-key"}
        self.match_info = {"name": name}
        if batch_id is not None:
            self.match_info["batch_id"] = batch_id
        self.query = query or {}
        self._payload = payload or {}

    async def json(self):
        return self._payload


class _FakeRuntime:
    name = "momo"

    def __init__(self, workspace_dir: Path, skill_manager: SkillManager):
        self.workspace_dir = workspace_dir
        self.skill_manager = skill_manager
        self.reruns = []
        self.recovery_resolutions = []

    async def _run_job_now(self, job, *, kind=None):
        self.reruns.append((kind, dict(job)))
        return True, f"Queued cron task [{job['id']}]"


def _server(tmp_path: Path, *, persistent_session_v1=False) -> tuple[WorkbenchApiServer, _FakeRuntime]:
    tasks_path = tmp_path / "tasks.json"
    tasks_path.write_text(
        json.dumps(
            {
                "crons": [
                    {
                        "id": "daily-report",
                        "agent": "momo",
                        "enabled": True,
                        "schedule": "0 9 * * *",
                        "prompt": "send report",
                    },
                    {
                        "id": "other-agent",
                        "agent": "lily",
                        "enabled": True,
                        "schedule": "0 10 * * *",
                    },
                ],
                "heartbeats": [],
                "nudges": [],
            }
        ),
        encoding="utf-8",
    )
    workspace = tmp_path / "workspaces" / "momo"
    workspace.mkdir(parents=True)
    manager = SkillManager(tmp_path, tasks_path)
    runtime = _FakeRuntime(workspace, manager)
    async def resolve_recovery_batch(**kwargs):
        runtime.recovery_resolutions.append(dict(kwargs))
        return {
            "batch_id": kwargs["batch_id"],
            "agent": kwargs["agent_name"],
            "status": "resolved",
            "state_changed": True,
            "resolution": {
                "action": "skip",
                "executed_total": 0,
                "failed_total": 0,
                "skipped_total": 2,
                "items": {},
            },
        }

    scheduler = SimpleNamespace(
        state={
            "crons": {"daily-report": 1_723_456_789.0},
            "heartbeats": {},
            "nudges": {},
            "recovery_batches": {
                "batch-1": {
                    "batch_id": "batch-1",
                    "agent": "momo",
                    "status": "pending",
                    "items": [
                        {
                            "kind": "cron",
                            "task_id": "daily-report",
                            "missed_count": 2,
                            "replay_limit": 1,
                            "due_at": [1.0, 2.0],
                        }
                    ],
                }
            },
        },
        resolve_recovery_batch=resolve_recovery_batch,
    )
    config_path = tmp_path / "agents.json"
    config_path.write_text(
        json.dumps({"global": {}, "agents": [{"name": "momo"}]}),
        encoding="utf-8",
    )
    global_config = SimpleNamespace(
        bridge_home=tmp_path,
        project_root=tmp_path,
        deployment_profile="personal",
        instance_id="HASHI1",
        persistent_session_v1=persistent_session_v1,
    )
    orchestrator = SimpleNamespace(runtimes=[runtime], scheduler=scheduler)
    server = WorkbenchApiServer(
        config_path=config_path, global_config=global_config, orchestrator=orchestrator,
    )
    server.admin_token = "fixture-owner-key"
    return server, runtime


@pytest.mark.asyncio
async def test_scheduler_list_and_status_use_hashi_authority(tmp_path):
    server, _runtime = _server(tmp_path)

    listed = await server.handle_agent_scheduler_jobs(
        _FakeRequest(query={"kind": "cron", "enabled": "true"})
    )
    list_payload = json.loads(listed.text)
    assert listed.status == 200
    assert list_payload["authority"] == "HASHI Scheduler"
    assert [job["job_id"] for job in list_payload["jobs"]] == ["daily-report"]
    assert list_payload["jobs"][0]["pending_recovery"] == [
        {
            "batch_id": "batch-1",
            "status": "pending",
            "missed_count": 2,
            "replayable_count": 1,
        }
    ]
    assert list_payload["jobs"][0]["her_v2_effort_policy"] == {
        "effective": "inherit",
        "source": "herv3_model_reasoning",
        "applies_to": "her-v2",
    }

    status = await server.handle_agent_scheduler_status(
        _FakeRequest(query={"kind": "cron", "job_id": "daily-report"})
    )
    status_payload = json.loads(status.text)
    assert status.status == 200
    assert status_payload["status"]["last_run"] == 1_723_456_789.0
    assert status_payload["status"]["job"]["schedule"] == "0 9 * * *"


@pytest.mark.asyncio
async def test_scheduler_run_history_reads_isolated_scheduler_receipts(tmp_path):
    server, runtime = _server(tmp_path)
    state_dir = runtime.workspace_dir / "state"
    state_dir.mkdir()
    (state_dir / "cross_session_receipts.json").write_text(
        json.dumps(
            {
                "version": 1,
                "next_sequence": 3,
                "receipts": [
                    {
                        "request_id": "req-direct",
                        "source": "telegram",
                        "summary": "direct",
                        "last_sequence": 1,
                    },
                    {
                        "request_id": "req-cron",
                        "source": "scheduler",
                        "summary": "Cron Task [daily-report]",
                        "status": "completed",
                        "completion_status": "completed",
                        "stop_reason": "end_turn",
                        "delivered": True,
                        "assistant_text": "report sent",
                        "last_sequence": 2,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    response = await server.handle_agent_scheduler_runs(
        _FakeRequest(query={"kind": "cron", "job_id": "daily-report", "limit": "5"})
    )
    payload = json.loads(response.text)
    assert response.status == 200
    assert payload["count"] == 1
    assert payload["runs"][0]["request_id"] == "req-cron"
    assert payload["runs"][0]["result"] == "report sent"


@pytest.mark.asyncio
async def test_scheduler_run_history_uses_typed_task_identity(tmp_path):
    server, runtime = _server(tmp_path)
    state_dir = runtime.workspace_dir / "state"
    state_dir.mkdir()
    (state_dir / "cross_session_receipts.json").write_text(
        json.dumps(
            {
                "version": 3,
                "next_sequence": 2,
                "receipts": [
                    {
                        "request_id": "req-typed-cron",
                        "source": "scheduler",
                        "activity_kind": "cron",
                        "task_id": "daily-report",
                        "summary": "Run the owner's morning report",
                        "status": "completed",
                        "completion_status": "completed",
                        "stop_reason": "end_turn",
                        "delivered": True,
                        "assistant_text": "typed report sent",
                        "last_sequence": 1,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    response = await server.handle_agent_scheduler_runs(
        _FakeRequest(query={"kind": "cron", "job_id": "daily-report"})
    )
    payload = json.loads(response.text)

    assert response.status == 200
    assert payload["count"] == 1
    assert payload["runs"][0]["request_id"] == "req-typed-cron"
    assert payload["runs"][0]["result"] == "typed report sent"


@pytest.mark.asyncio
async def test_scheduler_gateway_rerun_requires_exact_single_job_authorization(tmp_path):
    server, runtime = _server(tmp_path)

    denied = await server.handle_agent_run_job(
        _FakeRequest(
            payload={
                "kind": "cron",
                "job_id": "daily-report",
                "requested_by": "hashi_tool_gateway",
            }
        )
    )
    assert denied.status == 403
    assert runtime.reruns == []

    accepted = await server.handle_agent_run_job(
        _FakeRequest(
            payload={
                "kind": "cron",
                "job_id": "daily-report",
                "requested_by": "hashi_tool_gateway",
                "authorization": "explicit_user_authorization",
            }
        )
    )
    payload = json.loads(accepted.text)
    assert accepted.status == 200
    assert payload["ok"] is True
    assert [(kind, job["id"]) for kind, job in runtime.reruns] == [
        ("cron", "daily-report")
    ]


@pytest.mark.asyncio
async def test_scheduler_recovery_resolution_is_typed_and_agent_scoped(tmp_path):
    server, runtime = _server(tmp_path)

    direct = await server.handle_agent_scheduler_recovery_resolve(
        _FakeRequest(
            batch_id="batch-1",
            payload={"action": "skip"},
        )
    )
    assert direct.status == 403
    assert runtime.recovery_resolutions == []

    response = await server.handle_agent_scheduler_recovery_resolve(
        _FakeRequest(
            batch_id="batch-1",
            payload={
                "action": "skip",
                "requested_by": "hashi_tool_gateway",
            },
        )
    )
    payload = json.loads(response.text)

    assert response.status == 200
    assert payload["authority"] == "HASHI Scheduler"
    assert payload["batch_id"] == "batch-1"
    assert payload["resolution"]["skipped_total"] == 2
    assert runtime.recovery_resolutions == [
        {
            "agent_name": "momo",
            "batch_id": "batch-1",
            "action": "skip",
            "counts": None,
            "runtime_map": {"momo": runtime},
        }
    ]


@pytest.mark.asyncio
async def test_herv3_registry_resolves_recovery_through_worker_topology(tmp_path):
    server, runtime = _server(tmp_path)

    async with TestServer(server.app) as live_server:
        base_url = str(live_server.make_url("")).rstrip("/")
        resolutions = []

        def resolve_service_endpoint(service, *, expected_instance=None):
            resolutions.append((service, expected_instance))
            return {
                "service": service,
                "instance_id": "HASHI1",
                "base_url": base_url,
            }

        worker_facade = SimpleNamespace(
            is_function_worker_facade=True,
            resolve_service_endpoint=resolve_service_endpoint,
        )
        manager = FlexibleBackendManager.__new__(FlexibleBackendManager)
        manager.current_backend = SimpleNamespace(tool_registry=None)
        manager.secrets = {"workbench_admin_token": server.admin_token}
        manager.global_config = SimpleNamespace(
            instance_id="HASHI1",
            authorized_id=None,
        )
        manager.config = SimpleNamespace(name="momo", telegram_token_key="")
        manager.logger = SimpleNamespace(
            error=lambda *_args, **_kwargs: None,
            info=lambda *_args, **_kwargs: None,
        )
        manager.runtime = SimpleNamespace(
            name="momo",
            orchestrator=worker_facade,
            canonical_audit=None,
        )
        adapter_config = SimpleNamespace(
            name="momo",
            extra={},
            workspace_dir=tmp_path,
            access_scope="project",
            resolve_access_root=lambda: tmp_path,
        )
        manager._attach_tool_registry(
            {"allowed": ["hashi_scheduler_recovery_resolve"]},
            adapter_config,
        )
        registry = manager.current_backend.tool_registry
        from tests.test_scheduler_run_authorization import active_run
        binding = active_run(server)
        registry.audit_context.update(request_id=binding["request_id"],
                                      hashi_run_id=binding["run_id"],
                                      hashi_fencing_token=binding["fencing_token"])
        registry.audit_context["workbench_api_base_url"] = "http://127.0.0.1:9"

        result = await registry.execute(
            "hashi_scheduler_recovery_resolve",
            {"batch_id": "batch-1", "action": "skip"},
            "resolve-herv3-1",
        )

    assert result.is_error is False, result.output
    payload = json.loads(result.output)
    assert payload["batch_id"] == "batch-1"
    assert payload["resolution"]["skipped_total"] == 2
    # Credential audience and HTTP transport both resolve the same trusted endpoint.
    assert resolutions == [("workbench", "HASHI1"), ("workbench", "HASHI1")]
    assert runtime.recovery_resolutions == [
        {
            "agent_name": "momo",
            "batch_id": "batch-1",
            "action": "skip",
            "counts": None,
            "runtime_map": {"momo": runtime},
        }
    ]


@pytest.mark.asyncio
async def test_scheduler_owner_can_create_update_but_unauthenticated_delete_is_rejected(tmp_path):
    server, _runtime = _server(tmp_path)

    created = await server.handle_agent_scheduler_create(
        _FakeRequest(
            payload={
                "kind": "heartbeat",
                "task_id": "momo-loop-1",
                "interval_seconds": 60,
                "prompt": "check the work",
                "loop_max": 5,
            }
        )
    )
    created_payload = json.loads(created.text)
    assert created.status == 201
    assert created_payload["job"]["job"]["id"] == "momo-loop-1"

    updated = await server.handle_agent_scheduler_update(
        type(
            "Request",
            (),
            {
                "match_info": {"name": "momo", "job_id": "momo-loop-1"},
                "headers": {"X-Workbench-Token": "fixture-owner-key"},
                "json": _FakeRequest(
                    payload={
                        "kind": "heartbeat",
                        "enabled": False,
                        "interval_seconds": 120,
                        "prompt": "check the work again",
                    }
                ).json,
            },
        )()
    )
    updated_payload = json.loads(updated.text)
    assert updated.status == 200
    assert updated_payload["job"]["job"]["enabled"] is False
    assert updated_payload["job"]["job"]["interval_seconds"] == 120

    deleted = await server.handle_agent_scheduler_delete(
        type(
            "Request",
            (),
            {
                "match_info": {"name": "momo", "job_id": "momo-loop-1"},
                "headers": {},
                "json": _FakeRequest(
                    payload={
                        "kind": "heartbeat",
                        "requested_by": "hashi_tool_gateway",
                        "authorization": "explicit_user_authorization",
                    }
                ).json,
            },
        )()
    )
    assert deleted.status == 401
    assert _runtime.skill_manager.get_job("heartbeat", "momo-loop-1") is not None


@pytest.mark.asyncio
async def test_scheduler_mutation_rejects_other_agent_job(tmp_path):
    server, _runtime = _server(tmp_path)
    denied = await server.handle_agent_scheduler_update(
        type(
            "Request",
            (),
            {
                "match_info": {"name": "momo", "job_id": "other-agent"},
                "headers": {"X-Workbench-Token": "fixture-owner-key"},
                "json": _FakeRequest(payload={"kind": "cron", "enabled": False}).json,
            },
        )()
    )
    assert denied.status == 404


@pytest.mark.asyncio
async def test_scheduler_nudge_create_update_and_unauthenticated_delete(tmp_path):
    server, _runtime = _server(tmp_path)

    created = await server.handle_agent_scheduler_create(
        _FakeRequest(
            payload={
                "kind": "nudge",
                "task_id": "momo-nudge-1",
                "interval_minutes": 5,
                "exit_condition": "the report is sent",
                "max_nudges": 3,
            }
        )
    )
    created_payload = json.loads(created.text)
    assert created.status == 201
    assert created_payload["job"]["job"]["nudge_meta"]["max"] == 3
    assert "NUDGE_COMPLETE:momo-nudge-1" in created_payload["job"]["job"]["prompt"]

    updated = await server.handle_agent_scheduler_update(
        type(
            "Request",
            (),
            {
                "match_info": {"name": "momo", "job_id": "momo-nudge-1"},
                "headers": {"X-Workbench-Token": "fixture-owner-key"},
                "json": _FakeRequest(
                    payload={
                        "kind": "nudge",
                        "interval_seconds": 480,
                        "exit_condition": "the report is sent and acknowledged",
                        "max_nudges": 4,
                    }
                ).json,
            },
        )()
    )
    updated_payload = json.loads(updated.text)
    assert updated.status == 200
    updated_job = updated_payload["job"]["job"]
    assert updated_job["interval_seconds"] == 480
    assert updated_job["nudge_meta"]["max"] == 4
    assert "acknowledged" in updated_job["prompt"]

    deleted = await server.handle_agent_scheduler_delete(
        type(
            "Request",
            (),
            {
                "match_info": {"name": "momo", "job_id": "momo-nudge-1"},
                "headers": {},
                "json": _FakeRequest(
                    payload={
                        "kind": "nudge",
                        "authorization": "explicit_user_authorization",
                    }
                ).json,
            },
        )()
    )
    assert deleted.status == 401
    assert _runtime.skill_manager.get_job("nudge", "momo-nudge-1") is not None


@pytest.mark.asyncio
async def test_superloop_agent_api_binds_create_manage_delete_to_owner(tmp_path):
    server, _runtime = _server(tmp_path)

    created = await server.handle_agent_superloop_create(
        _FakeRequest(payload={"goal": "keep the migration moving"})
    )
    created_payload = json.loads(created.text)
    assert created.status == 201
    assert created_payload["authority"] == "HASHI Superloop"
    loop_id = created_payload["loop_id"]

    listed = await server.handle_agent_superloops(_FakeRequest())
    listed_payload = json.loads(listed.text)
    assert listed.status == 200
    assert [item["loop_id"] for item in listed_payload["loops"]] == [loop_id]

    fetched = await server.handle_agent_superloop_get(
        type(
            "Request",
            (),
            {"match_info": {"name": "momo", "loop_id": loop_id}},
        )()
    )
    fetched_payload = json.loads(fetched.text)
    assert fetched.status == 200
    assert fetched_payload["loop"]["owner_agent"] == "momo"

    updated = await server.handle_agent_superloop_update(
        type(
            "Request",
            (),
            {
                "match_info": {"name": "momo", "loop_id": loop_id},
                "headers": {"X-Workbench-Token": "fixture-owner-key"},
                "json": _FakeRequest(
                    payload={
                        "action": "task_add",
                        "title": "verify the next checkpoint",
                    }
                ).json,
            },
        )()
    )
    updated_payload = json.loads(updated.text)
    assert updated.status == 200
    assert updated_payload["task_id"]

    denied = await server.handle_agent_superloop_delete(
        type(
            "Request",
            (),
            {
                "match_info": {"name": "momo", "loop_id": loop_id},
                "headers": {"X-Workbench-Token": "fixture-owner-key"},
                "json": _FakeRequest(
                    payload={"requested_by": "hashi_tool_gateway"}
                ).json,
            },
        )()
    )
    assert denied.status == 403

    deleted = await server.handle_agent_superloop_delete(
        type(
            "Request",
            (),
            {
                "match_info": {"name": "momo", "loop_id": loop_id},
                "headers": {"X-Workbench-Token": "fixture-owner-key"},
                "json": _FakeRequest(
                    payload={
                        "requested_by": "hashi_tool_gateway",
                        "authorization": "explicit_user_authorization",
                    }
                ).json,
            },
        )()
    )
    deleted_payload = json.loads(deleted.text)
    assert deleted.status == 200
    assert deleted_payload["status"] == "deleted"

    listed_after = await server.handle_agent_superloops(_FakeRequest())
    assert json.loads(listed_after.text)["loops"] == []
# HASHI-Fingerprint: hfp_9ba0a064b6de48f6a5b9aa0cf7877b09
