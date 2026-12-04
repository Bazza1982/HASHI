"""An offline Workzone and a partly restored replacement stay local defects.

Two regressions share one cause: a single local failure was allowed to decide the
fate of the whole instance. A historical Workzone record pointing at an offline
share (Windows raises ``OSError [WinError 1326]``) aborted Agent startup, and the
Functions replacement then treated "one Agent did not come back" as a failed
candidate, rolled back onto the same defect, and killed the kernel.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator import runtime_handoff
from orchestrator.function_worker_supervisor import AgentRuntimeHandle
from orchestrator.runtime_app_host import RuntimeAppHost
from orchestrator.workzone import (
    access_roots_for_workzones,
    normalize_workzone_state,
    primary_workzone_path,
)

UNREACHABLE = "\\\\wsl.localhost\\Ubuntu-22.04\\home\\lily\\project"


def _unreachable_share(monkeypatch):
    """Make only the WSL share unreachable; every real path stays probeable."""

    real_is_dir = Path.is_dir

    def guarded(self, *args, **kwargs):
        if str(self).replace("/", "\\").casefold().startswith("\\\\wsl.localhost\\"):
            raise OSError(1326, "The user name or password is incorrect")
        return real_is_dir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_dir", guarded)


def test_an_unreachable_workzone_only_degrades_its_slot(tmp_path, monkeypatch):
    workspace = tmp_path / "agent"
    workspace.mkdir()
    _unreachable_share(monkeypatch)

    state = normalize_workzone_state(
        {"slots": [{"slot_id": "main", "path": UNREACHABLE, "enabled": True}]}
    )

    slot = state["slots"][0]
    assert slot["enabled"] is True
    assert slot["available"] is False
    assert slot["path"], "the historical record must be kept, not deleted"
    assert primary_workzone_path(state) is None


def test_an_agent_still_initialises_while_a_workzone_is_unreachable(
    tmp_path, monkeypatch
):
    from orchestrator import runtime_workzone

    workspace = tmp_path / "agent"
    workspace.mkdir()
    attached = tmp_path / "attached"
    attached.mkdir()
    _unreachable_share(monkeypatch)

    runtime = SimpleNamespace()
    installed = runtime_workzone.install_runtime_state(
        runtime,
        {
            "slots": [
                {"slot_id": "main", "path": UNREACHABLE, "enabled": True},
                {"slot_id": "1", "path": str(attached), "enabled": True},
            ]
        },
    )

    assert installed["slots"][0]["available"] is False
    # The Agent runs from its own workspace; the reachable zone still applies.
    assert runtime._workzone_dir is None
    assert runtime._workzone_dirs == (attached.resolve(),)

    roots = access_roots_for_workzones(
        workspace, installed, workspace_dir=workspace
    )
    assert attached.resolve() in roots


class _Process:
    """Stand-in Worker process; only liveness is observed here."""

    def __init__(self, alive: bool) -> None:
        self._alive = alive

    def is_alive(self) -> bool:
        return self._alive


def _client(name: str, *, alive: bool = True, closed: bool = False):
    return SimpleNamespace(
        agent_name=name,
        pid=4242,
        generation_id=f"sha256:{name}",
        generation=SimpleNamespace(to_dict=lambda: {"generation_id": f"sha256:{name}"}),
        generation_root=f"/generations/{name}",
        closed=closed,
        process=_Process(alive),
    )


def _runtime(name: str, *, alive: bool = True, closed: bool = False):
    """A real handle whose Worker may be gone while its handle and route stay."""

    return AgentRuntimeHandle(
        SimpleNamespace(), _client(name, alive=alive, closed=closed), {}
    )


def _host(*, runtimes, status=None):
    async def run():
        await asyncio.Event().wait()

    app = SimpleNamespace(
        agent_lifecycle=SimpleNamespace(manually_stopped_agents=set()),
        startup_status=dict(
            status
            or {
                "services_ready": True,
                "phase": "ready",
                "issues": [],
                "failed_agents": 0,
            }
        ),
        runtimes=list(runtimes),
        run=run,
    )
    host = RuntimeAppHost(None, {})
    host.app = app
    return host, app


def _old_host(*runtimes):
    return SimpleNamespace(
        runtimes=list(runtimes),
        function_workers=SimpleNamespace(_telegram_ingress={}),
        agent_lifecycle=SimpleNamespace(manually_stopped_agents=set()),
    )


async def _activate(host, handoff):
    try:
        return await host.activate(handoff)
    finally:
        if host.task is not None:
            host.task.cancel()
            await asyncio.gather(host.task, return_exceptions=True)


def _codes(app):
    return [issue["code"] for issue in app.startup_status["issues"]]


def test_the_handoff_only_lists_workers_that_still_serve():
    handoff = runtime_handoff.snapshot(
        _old_host(
            _runtime("alpha"),
            _runtime("beta", alive=False),
            _runtime("gamma", closed=True),
        ),
        serving_only=True,
    )

    # A retained handle whose Worker exited was not serving: requiring the
    # candidate to restore it would let a local failure decide the replacement.
    assert handoff["agents"] == ["alpha"]
    assert list(handoff["agent_generations"]) == ["alpha"]


def test_a_recovery_checkpoint_keeps_an_offline_agent_for_the_retry():
    old = _old_host(_runtime("alpha"), _runtime("beta", alive=False))

    # A crash-recovery checkpoint is not a replacement baseline: the Agent that
    # had already failed is still retried when the instance comes back.
    assert runtime_handoff.snapshot(old)["agents"] == ["alpha", "beta"]


@pytest.mark.asyncio
async def test_an_agent_offline_before_the_replacement_is_not_required_back():
    # The old host kept beta's handle and route after its Worker exited.
    handoff = runtime_handoff.snapshot(
        _old_host(_runtime("alpha"), _runtime("beta", alive=False)),
        serving_only=True,
    )

    host, app = _host(runtimes=[_runtime("alpha")])
    result = await _activate(host, handoff)

    assert result["status"] == "ready"
    assert "agent_restore_partial" not in _codes(app)
    assert app.startup_status["failed_agents"] == 0


@pytest.mark.asyncio
async def test_a_baseline_agent_whose_worker_is_gone_does_not_count_as_restored():
    # The candidate kept alpha's handle and route, but its Worker already exited.
    host, _app = _host(runtimes=[_runtime("alpha", alive=False)])

    with pytest.raises(RuntimeError, match="replacement failed to restore agents"):
        await _activate(host, {"agents": ["alpha"]})


@pytest.mark.asyncio
async def test_a_partial_restore_is_reported_instead_of_rolled_back():
    status = {
        "services_ready": True,
        "phase": "degraded",
        "issues": [],
        "agent_order": ["alpha", "beta"],
        "agent_states": {"alpha": "online", "beta": "failed"},
        "failed_agents": 1,
        "total": 2,
    }
    host, app = _host(runtimes=[_runtime("alpha")], status=status)

    result = await _activate(host, {"agents": ["alpha", "beta"]})

    assert result["status"] == "degraded"
    partial = [
        issue
        for issue in app.startup_status["issues"]
        if issue["code"] == "agent_restore_partial"
    ]
    assert len(partial) == 1
    assert partial[0]["severity"] == "warning"
    assert partial[0]["details"]["agents"] == ["beta"]
    # The receipt must not claim the instance is fully online...
    assert app.startup_status["failed_agents"] == 1
    # ...and beta counts once: it is already recorded as failed.
    assert [name for name, state in app.startup_status["agent_states"].items()
            if state == "failed"] == ["beta"]
    assert app.startup_status["total"] == 2


@pytest.mark.asyncio
async def test_an_agent_that_was_down_before_is_not_a_restore_requirement():
    status = {
        "services_ready": True,
        "phase": "degraded",
        "issues": [],
        "failed_agents": 3,
    }
    host, app = _host(runtimes=[_runtime("alpha")], status=status)

    result = await _activate(host, {"agents": ["alpha"]})

    assert result["status"] == "degraded"
    assert "agent_restore_partial" not in _codes(app)
    assert app.startup_status["failed_agents"] == 3


@pytest.mark.asyncio
async def test_a_candidate_that_restores_nobody_still_fails():
    host, _app = _host(runtimes=[])

    with pytest.raises(RuntimeError, match="replacement failed to restore agents"):
        await _activate(host, {"agents": ["alpha", "beta"]})
