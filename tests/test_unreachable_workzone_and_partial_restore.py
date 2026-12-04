"""An offline Workzone and a partly restored replacement stay local defects.

Two regressions share one cause: a single local failure was allowed to decide the
fate of the whole instance. A historical Workzone record pointing at an offline
share (Windows raises ``OSError [WinError 1326]``) aborted Agent startup, and the
Functions replacement then treated "one Agent did not come back" as a failed
candidate, rolled back onto the same defect, and killed the kernel.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator import runtime_handoff
from orchestrator.backend_preflight import BackendPreflight
from orchestrator.function_worker_supervisor import AgentRuntimeHandle
from orchestrator import kernel_process as kernel_module
from orchestrator.kernel_process import KernelRuntime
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


class _ServingClient:
    """Stand-in Worker client that can publish how it is willing to serve."""

    def __init__(
        self,
        name: str,
        *,
        alive: bool = True,
        phase: str | None = None,
        accepting: bool | None = None,
        backend_ready: bool | None = None,
    ) -> None:
        self.agent_name = name
        self.pid = 4242
        self.generation_id = f"sha256:{name}"
        self.generation = SimpleNamespace(to_dict=lambda: {"generation_id": f"sha256:{name}"})
        self.generation_root = f"/generations/{name}"
        self.closed = False
        self.process = _Process(alive)
        self.phase = phase
        self.accepting = accepting
        self.backend_ready = backend_ready
        self.handle = None
        self.calls: list[str] = []

    async def call(self, method, payload=None, timeout=None):
        self.calls.append(method)
        if method == "worker.quiesce":
            # A drained Worker really does stop taking work; the baseline must
            # already have been recorded by then.
            self.phase, self.accepting = "QUIESCED", False
            self.handle.metadata["worker_phase"] = "QUIESCED"
            self.handle.metadata["worker_accepting"] = False
        return {"phase": self.phase}


def _client(
    name: str,
    *,
    alive: bool = True,
    closed: bool = False,
    phase: str | None = None,
    accepting: bool | None = None,
    backend_ready: bool | None = None,
):
    return SimpleNamespace(
        agent_name=name,
        pid=4242,
        generation_id=f"sha256:{name}",
        generation=SimpleNamespace(to_dict=lambda: {"generation_id": f"sha256:{name}"}),
        generation_root=f"/generations/{name}",
        closed=closed,
        process=_Process(alive),
    )


def _runtime(
    name: str,
    *,
    alive: bool = True,
    closed: bool = False,
    phase: str | None = None,
    accepting: bool | None = None,
    backend_ready: bool | None = None,
):
    """A real handle whose Worker may be gone while its handle and route stay."""

    metadata: dict = {}
    if phase is not None:
        metadata["worker_phase"] = phase
    if accepting is not None:
        metadata["worker_accepting"] = accepting
    if backend_ready is not None:
        metadata["backend_ready"] = backend_ready
    return AgentRuntimeHandle(
        SimpleNamespace(),
        _client(name, alive=alive, closed=closed),
        metadata,
    )


def _worker(
    name: str,
    *,
    phase: str = "ACTIVE",
    accepting: bool = True,
    alive: bool = True,
    backend_ready: bool = True,
):
    """A real handle over a Worker that can be drained by the real quiesce."""

    client = _ServingClient(name, alive=alive, phase=phase, accepting=accepting)
    metadata = {
        "worker_phase": phase,
        "worker_accepting": accepting,
        "backend_ready": backend_ready,
    }
    handle = AgentRuntimeHandle(SimpleNamespace(), client, metadata)
    client.handle = handle
    return handle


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


def test_the_handoff_keeps_a_worker_that_already_exited_for_the_retry():
    handoff = runtime_handoff.snapshot(
        _old_host(
            _runtime("alpha"),
            _runtime("beta", alive=False),
            _runtime("gamma", closed=True),
        )
    )

    # A Worker that already exited keeps its slot in the checkpoint: dropping it
    # here is what let one replacement erase an Agent from every later recovery.
    assert handoff["agents"] == ["alpha", "beta", "gamma"]
    assert list(handoff["agent_generations"]) == ["alpha", "beta", "gamma"]


def test_a_recovery_checkpoint_keeps_an_offline_agent_for_the_retry():
    old = _old_host(_runtime("alpha"), _runtime("beta", alive=False))

    # A crash-recovery checkpoint is not a replacement baseline: the Agent that
    # had already failed is still retried when the instance comes back.
    assert runtime_handoff.snapshot(old)["agents"] == ["alpha", "beta"]


@pytest.mark.asyncio
async def test_an_agent_offline_before_the_replacement_is_not_required_back():
    # The old host kept beta's handle and route after its Worker exited, so
    # beta stays a retry target while only alpha must come back.
    handoff = {"agents": ["alpha", "beta"], "serving_agents": ["alpha"]}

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
        await _activate(host, {"agents": ["alpha"], "serving_agents": ["alpha"]})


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
    # A baseline this generation recorded is trustworthy: nothing back is a
    # failed candidate, and this generation's rollback can act on it.
    host, _app = _host(runtimes=[])

    with pytest.raises(RuntimeError, match="replacement failed to restore agents"):
        await _activate(
            host, {"agents": ["alpha", "beta"], "serving_agents": ["alpha", "beta"]}
        )


@pytest.mark.parametrize(
    ("phase", "accepting", "backend_ready"),
    [
        ("ACTIVE", True, True),
        ("ACTIVE", False, True),
        ("ACTIVE", True, False),
        ("QUIESCED", False, True),
        ("DRAINING", True, True),
        ("FAILED", False, False),
    ],
)
def test_the_serving_rule_is_the_startup_readiness_rule(
    phase, accepting, backend_ready
):
    """Alive is not enough: one rule decides, so the two cannot drift apart."""

    from orchestrator.startup_manager import StartupManager

    handle = _runtime(
        "alpha", phase=phase, accepting=accepting, backend_ready=backend_ready
    )
    assert runtime_handoff.worker_is_serviceable(handle) is (
        StartupManager._runtime_is_online(handle, "")
    )
    assert runtime_handoff.worker_is_serviceable(handle) is (
        phase == "ACTIVE" and accepting and backend_ready
    )


@pytest.mark.asyncio
async def test_the_baseline_is_recorded_before_draining_pauses_every_worker():
    """The real quiesce entry: one serving Agent, one paused before the swap."""

    alpha = _worker("alpha")
    beta = _worker("beta", phase="QUIESCED", accepting=False)
    app = SimpleNamespace(
        _restart_request=None,
        _startup_tasks={},
        _handoff_draining=False,
        reboot_manager=None,
        whatsapp=None,
        api_gateway=None,
        connector_task=None,
        runtimes=[alpha, beta],
        function_workers=SimpleNamespace(_telegram_ingress={}),
        agent_lifecycle=SimpleNamespace(manually_stopped_agents=set()),
        startup_status={
            "services_ready": True,
            "agent_states": {"alpha": "online", "beta": "failed"},
        },
    )
    host = RuntimeAppHost(None, {})
    host.app = app
    # quiesce only runs while the shared Functions task is still serving.
    stopped = asyncio.Event()
    host.task = asyncio.get_running_loop().create_task(stopped.wait())
    try:
        handoff = await host.quiesce()
    finally:
        stopped.set()
        await asyncio.gather(host.task, return_exceptions=True)

    # Both Agents keep their retry slot in the checkpoint...
    assert handoff["agents"] == ["alpha", "beta"]
    # ...but only the one that served before the drain is required back.
    assert handoff["serving_agents"] == ["alpha"]
    # The ordinary drain really did pause every Worker.
    assert alpha.metadata["worker_phase"] == "QUIESCED"
    assert beta.client.calls == ["worker.quiesce"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "worker",
    [
        {"phase": "QUIESCED", "accepting": False},
        {"phase": "ACTIVE", "accepting": False},
        {"phase": "ACTIVE", "accepting": True, "backend_ready": False},
    ],
    ids=["quiesced-refusing-work", "active-not-accepting", "backend-not-ready"],
)
async def test_a_candidate_worker_that_cannot_serve_has_not_restored_its_agent(worker):
    """A live process that will not take work must not satisfy the candidate."""

    host, _app = _host(runtimes=[_runtime("alpha", **worker)])

    with pytest.raises(RuntimeError, match="replacement failed to restore agents"):
        await _activate(host, {"agents": ["alpha"], "serving_agents": ["alpha"]})


@pytest.mark.asyncio
async def test_a_candidate_worker_that_serves_counts_as_restored():
    host, _app = _host(
        runtimes=[_runtime("alpha", phase="ACTIVE", accepting=True, backend_ready=True)]
    )

    result = await _activate(host, {"agents": ["alpha"], "serving_agents": ["alpha"]})

    assert result["status"] == "ready"


def test_a_manually_stopped_agent_is_not_revived_by_the_retry_set():
    old = _old_host(_runtime("alpha"))
    old.selected_agents = {"alpha", "gamma"}
    old.agent_lifecycle.manually_stopped_agents = {"gamma"}

    # gamma was stopped on purpose: a checkpoint must not start it again.
    assert runtime_handoff.snapshot(old)["agents"] == ["alpha"]


@pytest.mark.asyncio
async def test_a_committed_replacement_keeps_an_agent_that_was_already_down(tmp_path):
    """The required set must never become the retry set (review round 4)."""

    old = _old_host(_worker("alpha"), _worker("beta", alive=False))
    old.startup_status = {"agent_states": {"alpha": "online", "beta": "failed"}}
    old.selected_agents = {"alpha", "beta"}
    old._restart_request = None
    old._startup_tasks = {}
    old._handoff_draining = False
    old.reboot_manager = None
    old.whatsapp = None
    old.api_gateway = None
    old.connector_task = None
    old_host = RuntimeAppHost(None, {})
    old_host.app = old
    stopped = asyncio.Event()
    old_host.task = asyncio.get_running_loop().create_task(stopped.wait())
    try:
        handoff = await old_host.quiesce()
    finally:
        stopped.set()
        await asyncio.gather(old_host.task, return_exceptions=True)

    # beta never served, so it must not be required back...
    assert handoff["serving_agents"] == ["alpha"]
    # ...but it stays a retry target of the handover.
    assert handoff["agents"] == ["alpha", "beta"]

    async def run():
        await asyncio.Event().wait()

    app = SimpleNamespace(
        paths=SimpleNamespace(bridge_home=tmp_path),
        shared_generation_id="sha256:new",
        runtimes=[_worker("alpha")],
        selected_agents=None,
        agent_lifecycle=SimpleNamespace(manually_stopped_agents=set()),
        startup_status={
            "services_ready": True,
            "phase": "degraded",
            "issues": [],
            "agent_order": ["alpha", "beta"],
            "agent_states": {"alpha": "online", "beta": "failed"},
            "failed_agents": 1,
            "total": 2,
        },
        startup_manager=SimpleNamespace(reconcile_connector_status=lambda **kwargs: None),
        function_workers=SimpleNamespace(
            _telegram_ingress={}, schedule_topology=lambda: None
        ),
        api_gateway=None,
        run=run,
    )
    host = RuntimeAppHost(None, {})
    host.app = app
    try:
        result = await host.activate(handoff)
        # One Candidate is not failed by an Agent that was already down before
        # the swap: alpha came back, so the replacement is accepted...
        assert result["status"] == "degraded"
        assert "agent_restore_partial" not in _codes(app)
        assert app.startup_status["failed_agents"] == 1
        # ...and beta is asked to start again instead of being forgotten.
        assert app.selected_agents == {"alpha", "beta"}

        await host.commit()

        record = json.loads(
            (tmp_path / "state" / "instance" / "function-topology.json").read_text()
        )
        assert record["shared_generation_id"] == "sha256:new"
        # The committed checkpoint must still ask for beta on the next recovery,
        # even though the candidate never managed to bring its Worker back.
        assert record["handoff"]["agents"] == ["alpha", "beta"]
        assert runtime_handoff.load(app)["agents"] == ["alpha", "beta"]
    finally:
        if host.connector_task is not None:
            host.connector_task.cancel()
            await asyncio.gather(host.connector_task, return_exceptions=True)
        if host.task is not None:
            host.task.cancel()
            await asyncio.gather(host.task, return_exceptions=True)


# ---------------------------------------------------------------------------
# First adoption: the outgoing generation predates `serving_agents`.
# ---------------------------------------------------------------------------

_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.asyncio
async def test_an_old_handoff_never_fails_the_candidate_on_agents():
    """A pre-fix handoff lists handles, not what served, so it cannot decide."""

    host, app = _host(
        runtimes=[_runtime("alpha", phase="ACTIVE", accepting=True, backend_ready=True)],
    )
    app.startup_status["agent_states"] = {"alpha": "online", "beta": "failed"}

    result = await _activate(host, {"agents": ["alpha", "beta"]})

    assert result["status"] == "ready"
    # beta did not come back. Reporting it is the whole answer: failing the
    # candidate would only hand the rollback to the generation that wrote this
    # list, which requires beta back and cannot be made tolerant from here.
    assert _codes(app) == ["agent_restore_partial"]
    assert app.startup_status["agent_states"]["beta"] == "failed"
    # ...and beta is still asked to start again.
    assert app.selected_agents == {"alpha", "beta"}


@pytest.mark.asyncio
async def test_an_old_handoff_never_fails_even_when_nothing_came_back():
    host, app = _host(runtimes=[])

    result = await _activate(host, {"agents": ["beta"]})

    assert result["status"] == "ready"
    assert _codes(app) == ["agent_restore_partial"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handoff",
    [
        {"agents": ["alpha", "gamma"], "manually_stopped_agents": ["gamma"]},
        {
            "agents": ["alpha", "gamma"],
            "serving_agents": ["alpha"],
            "manually_stopped_agents": ["gamma"],
        },
    ],
    ids=["old-handoff", "serving-handoff"],
)
async def test_a_manually_stopped_agent_is_not_required_back(handoff):
    host, app = _host(
        runtimes=[_runtime("alpha", phase="ACTIVE", accepting=True, backend_ready=True)],
    )
    app.agent_lifecycle.manually_stopped_agents = {"gamma"}

    result = await _activate(host, handoff)

    assert result["status"] == "ready"
    assert _codes(app) == []
    assert app.startup_status.get("failed_agents", 0) == 0


class _CoreProcess:
    def __init__(self, pid):
        self.pid = pid
        self.alive = True

    def is_alive(self):
        return self.alive


class _CorePeer:
    """The Core side of the framed transport, without a child process."""

    def __init__(self, *, handoff=None, activate=None, activation_error=None):
        self.handoff = handoff
        self.activate = activate
        self.activation_error = activation_error
        self.calls = []

    async def request(self, method, params=None, timeout=None):
        self.calls.append(method)
        if method == "quiesce":
            return self.handoff or {}
        if method == "activate":
            if self.activation_error is not None:
                raise self.activation_error
            handoff = (params or {}).get("handoff") or {}
            if self.activate is not None:
                return await self.activate(handoff)
            return {"status": "ready"}
        return {"ok": True}


class _CoreClient:
    def __init__(self, pid, peer):
        self.process = _CoreProcess(pid)
        self.peer = peer

    async def close(self):
        self.process.alive = False


def _generation(tmp_path, name):
    return {
        "generation_root": str(tmp_path / name),
        "manifest": {"generation_id": f"sha256:{name}"},
    }


def _kernel_with(tmp_path, monkeypatch, *, old, candidate, restored):
    async def prepare(_cls, bootstrap):
        return restored if bootstrap.get("restore") else candidate

    monkeypatch.setattr(kernel_module.ProcessClient, "prepare", classmethod(prepare))
    monkeypatch.setattr(kernel_module, "validate_artifact_identity", lambda *a, **k: None)
    monkeypatch.setattr(kernel_module, "compare_runtime_fingerprints", lambda *a, **k: None)
    monkeypatch.setattr(kernel_module, "_observed_runtime", lambda *a, **k: object())

    kernel = KernelRuntime(_ROOT, tmp_path, SimpleNamespace(to_dict=lambda: {}))
    kernel.active, kernel.release = old, _generation(tmp_path, "previous")
    monkeypatch.setattr(kernel, "verify_supplied_release", lambda release: None)
    kernel.bootstrap = lambda release, handoff=None, **flags: {
        "restore": bool(flags.get("restore"))
    }
    published = []
    kernel.publish = lambda phase, **extra: published.append((phase, extra))
    return kernel


def _host_with(runtimes, states):
    async def run():
        await asyncio.Event().wait()

    app = SimpleNamespace(
        agent_lifecycle=SimpleNamespace(manually_stopped_agents=set()),
        startup_status={
            "services_ready": True,
            "phase": "ready",
            "issues": [],
            "agent_states": dict(states),
        },
        runtimes=list(runtimes),
        selected_agents=None,
        run=run,
    )
    host = RuntimeAppHost(None, {})
    host.app = app
    return host, app


async def _stop_host(host):
    if host.task is not None:
        host.task.cancel()
        await asyncio.gather(host.task, return_exceptions=True)


@pytest.mark.asyncio
async def test_the_first_adoption_from_an_older_generation_completes(
    tmp_path, monkeypatch
):
    """main b66ec2bd -> this branch: the offline Agent cannot fail the swap."""

    candidate_host, candidate_app = _host_with(
        [_runtime("alpha", phase="ACTIVE", accepting=True, backend_ready=True)],
        {"alpha": "online", "beta": "failed"},
    )

    async def candidate_activate(handoff):
        return await candidate_host.activate(handoff)

    old = _CoreClient(101, _CorePeer(handoff={"agents": ["alpha", "beta"]}))
    candidate = _CoreClient(202, _CorePeer(activate=candidate_activate))
    restored = _CoreClient(303, _CorePeer())
    kernel = _kernel_with(
        tmp_path, monkeypatch, old=old, candidate=candidate, restored=restored
    )
    try:
        assert (
            await kernel.replace(
                _generation(tmp_path, "candidate"), operation_id="a" * 32
            )
            is True
        )
    finally:
        await _stop_host(candidate_host)

    outcome = kernel.last_replacement_outcome
    # The candidate came up, so the pre-fix generation never had to roll back.
    assert outcome["result"] == "committed"
    assert outcome["rollback"]["attempted"] is False
    assert kernel.active is candidate
    # The Agent that served before the swap still serves on this generation...
    assert runtime_handoff.live_agent_names(
        candidate_app, candidate_app.startup_status["agent_states"]
    ) == ["alpha"]
    # ...and the one that was already down keeps its retry slot.
    assert candidate_app.selected_agents == {"alpha", "beta"}
    assert _codes(candidate_app) == ["agent_restore_partial"]


@pytest.mark.asyncio
async def test_a_failed_candidate_after_adoption_leaves_the_previous_generation_serving(
    tmp_path, monkeypatch
):
    """Every later swap hands the rollback this generation's serving baseline."""

    restored_host, restored_app = _host_with(
        [_runtime("alpha", phase="ACTIVE", accepting=True, backend_ready=True)],
        {"alpha": "online", "beta": "failed"},
    )

    async def restored_activate(handoff):
        return await restored_host.activate(handoff)

    old = _CoreClient(
        101, _CorePeer(handoff={"agents": ["alpha", "beta"], "serving_agents": ["alpha"]})
    )
    candidate = _CoreClient(
        202, _CorePeer(activation_error=RuntimeError("candidate broke"))
    )
    restored = _CoreClient(303, _CorePeer(activate=restored_activate))
    kernel = _kernel_with(
        tmp_path, monkeypatch, old=old, candidate=candidate, restored=restored
    )
    try:
        assert (
            await kernel.replace(
                _generation(tmp_path, "candidate"), operation_id="b" * 32
            )
            is False
        )
    finally:
        await _stop_host(restored_host)

    outcome = kernel.last_replacement_outcome
    assert outcome["result"] == "rolled_back"
    assert outcome["rollback"] == {
        "attempted": True,
        "succeeded": True,
        "mode": "restore_previous",
    }
    # The previous generation is serving again, with the Agent that served
    # before the swap back and the Agent that was already down still retried.
    assert kernel.active is restored
    assert runtime_handoff.live_agent_names(
        restored_app, restored_app.startup_status["agent_states"]
    ) == ["alpha"]
    assert restored_app.selected_agents == {"alpha", "beta"}
    assert _codes(restored_app) == []


@pytest.mark.asyncio
async def test_a_first_adoption_never_rolls_back_onto_the_older_generation(
    tmp_path, monkeypatch
):
    """The old list cannot fail the candidate, so no rollback is attempted.

    Rolling back here would hand the same list to the generation that wrote it:
    that generation requires every Agent in it to come back, which is exactly
    how the reported incident ended with no active generation at all.
    """

    candidate_host, candidate_app = _host_with([], {})
    candidate_app.startup_status["agent_states"] = {
        "alpha": "failed",
        "beta": "failed",
    }

    async def candidate_activate(handoff):
        return await candidate_host.activate(handoff)

    old = _CoreClient(101, _CorePeer(handoff={"agents": ["alpha", "beta"]}))
    candidate = _CoreClient(202, _CorePeer(activate=candidate_activate))
    restored = _CoreClient(303, _CorePeer(activate=None, activation_error=None))
    kernel = _kernel_with(
        tmp_path, monkeypatch, old=old, candidate=candidate, restored=restored
    )
    try:
        assert (
            await kernel.replace(
                _generation(tmp_path, "candidate"), operation_id="c" * 32
            )
            is True
        )
    finally:
        await _stop_host(candidate_host)

    outcome = kernel.last_replacement_outcome
    assert outcome["result"] == "committed"
    assert outcome["rollback"]["attempted"] is False
    assert kernel.active is candidate
    # Nothing came back, and that is reported instead of killing the instance.
    assert _codes(candidate_app) == ["agent_restore_partial"]
    assert candidate_app.selected_agents == {"alpha", "beta"}


class _AgentConfig:
    """Only the fields the startup manager reads from a config row."""

    def __init__(self, name: str, engine: str = "shadow") -> None:
        self.name = name
        self.is_active = True
        self.engine = engine


@pytest.fixture
def startup_config(tmp_path):
    return SimpleNamespace(
        claude_cmd="claude",
        codex_cmd=str(tmp_path / "missing-codex.exe"),
        workbench_port=0,
    )


def _startup_kernel(*, tolerate: bool):
    """Run real backend preflight with isolated Agent and Worker fixtures."""

    preflight = BackendPreflight()

    async def run():  # pragma: no cover - only the agent start path is driven
        await asyncio.Event().wait()

    return SimpleNamespace(
        selected_agents=None,
        isolated_agents=(),
        runtimes=[],
        startup_status={"agent_states": {}, "issues": []},
        _allow_empty_start=False,
        _tolerate_start_without_workers=tolerate,
        _check_backend_availability=preflight.check_backend_availability,
        _partition_agents_by_availability=preflight.partition_agents_by_availability,
        _load_whatsapp_cfg=lambda: ({}, {}),
        run=run,
    )


def _startup_manager(kernel, monkeypatch):
    from orchestrator.startup_manager import StartupManager

    async def no_banner(*args, **kwargs):
        return None

    monkeypatch.setattr(StartupManager, "_show_startup_header", lambda *a, **k: None)
    monkeypatch.setattr(StartupManager, "_run_startup_banner", no_banner)
    return StartupManager(kernel, console_handler=None)


@pytest.mark.asyncio
async def test_an_older_handoff_tolerates_a_replacement_that_starts_no_worker(
    monkeypatch, startup_config
):
    """A first adoption that comes up empty keeps the instance instead of dying.

    Failing this candidate hands the old handoff back to the generation that
    wrote it, whose restore requires every Agent of that list and then fails on
    an Agent that was already gone: no active generation is left at all. The
    real startup manager must therefore report the empty start and let the
    replacement continue in a degraded state.
    """

    kernel = _startup_kernel(tolerate=True)
    manager = _startup_manager(kernel, monkeypatch)

    ok, _ = await manager.start_initial_agents(
        startup_config, [_AgentConfig("alpha")], {}
    )

    assert ok is True
    assert kernel.runtimes == []


@pytest.mark.parametrize("engine", ["shadow", "codex-cli"])
@pytest.mark.asyncio
async def test_a_trusted_baseline_still_fails_when_no_worker_starts(
    engine, monkeypatch, startup_config
):
    """This generation's own baseline keeps the strict rule.

    Its rollback names only the Agents that served and is executed by this
    code, so a candidate that starts nobody really failed and must be rolled
    back instead of being adopted empty.
    """

    kernel = _startup_kernel(tolerate=False)
    manager = _startup_manager(kernel, monkeypatch)

    ok, _ = await manager.start_initial_agents(
        startup_config, [_AgentConfig("alpha", engine)], {}
    )

    assert ok is False


@pytest.mark.asyncio
async def test_only_an_older_replacement_handoff_tolerates_an_empty_start():
    """The tolerance is scoped to the case it protects."""

    cases = [
        ({"agents": ["alpha", "beta"]}, True, True),
        ({"agents": ["alpha"], "serving_agents": []}, True, False),
        ({"agents": ["alpha"]}, False, False),
    ]
    for handoff, replacement_candidate, expected in cases:
        host, app = _host_with([], {"alpha": "failed"})
        app._shared_replacement_candidate = replacement_candidate
        try:
            result = await _activate(host, dict(handoff))
        finally:
            await _stop_host(host)
        assert app._tolerate_start_without_workers is expected, handoff
        assert result["status"] == "ready"


@pytest.mark.parametrize("rollback_engine", ["shadow", "codex-cli"])
@pytest.mark.asyncio
async def test_recover_agents_after_first_degraded_adoption_and_rejected_downgrade(
    rollback_engine, tmp_path, monkeypatch, startup_config
):
    import main as entrypoint
    from orchestrator import banner
    from orchestrator.startup_manager import StartupManager

    monkeypatch.setattr(banner, "show_startup_banner", lambda **_: None)
    monkeypatch.setattr(banner, "show_startup_header", lambda **_: None)

    def prepared_host(name, pid, *, ready=(), restore=False, legacy=False):
        app = _startup_kernel(tolerate=False)
        app.paths = SimpleNamespace(bridge_home=tmp_path)
        app.shared_generation_id = f"sha256:{name}"
        app.agent_lifecycle = SimpleNamespace(manually_stopped_agents=set())
        app.function_workers = SimpleNamespace(_telegram_ingress={})
        app.api_gateway = app.whatsapp = app.reboot_manager = app._restart_request = None
        app._startup_tasks = {}
        app._handoff_draining = True
        app._shared_replacement_candidate = not restore
        app.enable_api_gateway = False
        app.worker_attempts = []
        manager = app.startup_manager = StartupManager(app, console_handler=None)
        manager.reconcile_connector_status = lambda **_: None

        async def start_worker(agent):
            app.worker_attempts.append(agent)
            if agent in ready:
                app.runtimes.append(_worker(agent))
                return True, "Worker ready"
            return False, "Worker could not start"

        app.start_agent = start_worker
        engine = rollback_engine if restore else "shadow"

        async def run():
            configs = [_AgentConfig(agent, engine) for agent in ("alpha", "beta")]
            ok, _ = await manager.start_initial_agents(startup_config, configs, {})
            if not ok:
                return
            app.startup_status.update(
                services_ready=True,
                phase="degraded" if app.startup_status["degraded"] else "ready",
            )
            await asyncio.Event().wait()

        async def no_external_connectors():
            return None

        app.run = run
        host = RuntimeAppHost(None, {"restore": restore})
        host.app = app
        host._activate_connectors = no_external_connectors
        peer = _CorePeer()

        async def request(method, params=None, timeout=None):
            peer.calls.append(method)
            result = await host.request(method, params or {})
            if legacy and method == "activate":
                # The published legacy host requires every name in agents.
                missing = set(params["handoff"]["agents"]) - {rt.name for rt in app.runtimes}
                if missing:
                    raise RuntimeError(f"replacement failed to restore agents: {sorted(missing)}")
            return result

        peer.request = request
        client = _CoreClient(pid, peer)
        client.requested_exit = False
        return host, app, client

    first_host, first_app, first = prepared_host("degraded", 202)
    legacy_host, legacy_app, legacy = prepared_host("legacy", 303, ready={"alpha"}, legacy=True)
    rollback_host, rollback_app, rollback = prepared_host("degraded", 404, restore=True)
    recovered_host, recovered_app, recovered = prepared_host(
        "recovered", 505, ready={"alpha"}
    )
    old = _CoreClient(101, _CorePeer(handoff={"agents": ["alpha", "beta"]}))
    kernel = _kernel_with(tmp_path, monkeypatch, old=old, candidate=first, restored=rollback)
    candidates = iter((first, legacy, recovered))

    async def prepare(_cls, bootstrap):
        return rollback if bootstrap.get("restore") else next(candidates)

    monkeypatch.setattr(kernel_module.ProcessClient, "prepare", classmethod(prepare))
    running = None
    try:
        assert await kernel.replace(_generation(tmp_path, "degraded")) is True
        assert kernel.active is first
        assert not first_app.runtimes
        assert "agent_restore_partial" in _codes(first_app)
        assert runtime_handoff.load(first_app)["agents"] == ["alpha", "beta"]

        assert await kernel.replace(_generation(tmp_path, "legacy")) is False
        assert runtime_handoff.live_agent_names(legacy_app) == ["alpha"]
        assert kernel.last_replacement_outcome["result"] == "rolled_back"
        assert kernel.active is rollback
        assert rollback_app.startup_status["services_ready"] is True
        assert rollback_app.startup_status["phase"] == "degraded"
        assert not rollback_host.task.done()
        assert not rollback_app.runtimes
        assert "agent_restore_partial" in _codes(rollback_app)
        assert rollback_app.startup_status["agent_states"] == {
            "alpha": "failed",
            "beta": "failed",
        }
        rollback_snapshot = runtime_handoff.load(rollback_app)
        assert rollback_snapshot["agents"] == ["alpha", "beta"]
        if rollback_engine == "codex-cli":
            assert rollback_app.worker_attempts == []
            issue = next(
                issue for issue in rollback_app.startup_status["issues"]
                if issue["code"] == "agent_backend_unavailable"
            )
            assert issue["severity"] == "warning"
            assert issue["details"]["agents"] == ["alpha", "beta"]
            assert all(
                "missing-codex.exe" in reason
                for reason in issue["details"]["reasons"].values()
            )

        # Queue the operator's worker-independent adoption through the real
        # entrypoint. The Core loop consumes the request and writes its receipt.
        async def already_running():
            return None

        async def qualify_recovered(*_, **__):
            return _generation(tmp_path, "recovered")

        monkeypatch.setattr(kernel, "start", already_running)
        monkeypatch.setattr(kernel, "selected_functions_runtime", lambda: None)
        monkeypatch.setattr(kernel_module, "qualify", qualify_recovered)
        monkeypatch.setattr(entrypoint, "load_core_runtime_selection",
                            lambda _: SimpleNamespace(core=None))
        monkeypatch.setattr(entrypoint, "bind_process_runtime", lambda *_, **__: None)
        kernel_module.write_record(kernel.state_dir / "kernel.json", {"phase": "active"})
        assert entrypoint.main(["--bridge-home", str(tmp_path), "--replace-functions"]) == 0
        (request_path,) = (kernel.state_dir / "kernel-requests").glob("*.json")
        receipt_path = kernel.state_dir / f"replacement-{request_path.stem}.json"
        running = asyncio.create_task(kernel.run())
        async with asyncio.timeout(5):
            while not receipt_path.is_file():
                if running.done():
                    await running
                await asyncio.sleep(0.01)

        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert receipt["ok"] is True
        assert receipt["outcome"]["result"] == "committed"
        assert kernel.active is recovered
        assert runtime_handoff.live_agent_names(recovered_app) == ["alpha"]
        assert recovered_app.startup_status["agent_states"]["beta"] == "failed"
        assert runtime_handoff.load(recovered_app)["agents"] == ["alpha", "beta"]
    finally:
        if running is not None:
            kernel.stop_event.set()
            await asyncio.gather(running, return_exceptions=True)
        for host in (first_host, legacy_host, rollback_host, recovered_host):
            if host.connector_task is not None:
                host.connector_task.cancel()
                await asyncio.gather(host.connector_task, return_exceptions=True)
            await _stop_host(host)
