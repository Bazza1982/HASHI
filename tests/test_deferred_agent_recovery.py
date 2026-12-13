"""R6 regressions: a failed gating Agent must not end the boot, and shutdown must
cancel deferred starts. Two P1s from the fourth-round review (card dcead33a)."""
from __future__ import annotations

import asyncio
import inspect

import pytest

from orchestrator import startup_manager as sm
from orchestrator.shutdown_manager import ShutdownManager


def _manager(kernel):
    manager = object.__new__(sm.StartupManager)
    manager.kernel = kernel
    return manager


class _Kernel:
    def __init__(self, runtimes=None):
        self.runtimes = dict(runtimes or {})
        self._deferred_agent_starts: list[asyncio.Task] = []
        self.is_stopping = False
        self.startup_status: dict = {}


@pytest.mark.asyncio
async def test_a_failed_gating_agent_waits_for_the_deferred_worker():
    kernel = _Kernel()
    manager = _manager(kernel)

    async def _support():
        for _ in range(3):
            await asyncio.sleep(0)
        kernel.runtimes["support"] = object()

    kernel._deferred_agent_starts.append(asyncio.create_task(_support()))
    await manager._await_first_healthy_deferred()

    assert list(kernel.runtimes) == ["support"]


@pytest.mark.asyncio
async def test_every_deferred_candidate_failing_leaves_the_decision_to_the_caller():
    kernel = _Kernel()
    manager = _manager(kernel)

    async def _broken():
        await asyncio.sleep(0)
        raise RuntimeError("worker refused")

    for _ in range(2):
        task = asyncio.create_task(_broken())
        task.add_done_callback(lambda t: t.exception())
        kernel._deferred_agent_starts.append(task)

    await manager._await_first_healthy_deferred()

    assert kernel.runtimes == {}
    assert all(task.done() for task in kernel._deferred_agent_starts)


@pytest.mark.asyncio
async def test_a_hung_deferred_start_cannot_hold_the_boot_open(monkeypatch):
    monkeypatch.setattr(sm, "DEFERRED_AGENT_RECOVERY_WAIT_SECONDS", 0.05)
    kernel = _Kernel()
    manager = _manager(kernel)
    kernel._deferred_agent_starts.append(asyncio.create_task(asyncio.sleep(30)))

    loop = asyncio.get_running_loop()
    started = loop.time()
    await manager._await_first_healthy_deferred()

    assert loop.time() - started < 1.0
    assert kernel.runtimes == {}


@pytest.mark.asyncio
async def test_a_registered_runtime_skips_the_wait_entirely():
    kernel = _Kernel({"assistant": object()})
    manager = _manager(kernel)
    kernel._deferred_agent_starts.append(asyncio.create_task(asyncio.sleep(30)))

    await manager._await_first_healthy_deferred()

    assert list(kernel.runtimes) == ["assistant"]


def test_the_startup_method_awaits_the_deferred_recovery():
    source = inspect.getsource(sm.StartupManager.start_initial_agents)
    assert "await self._await_first_healthy_deferred()" in source


def test_the_banner_hands_the_start_list_to_the_runtime():
    source = inspect.getsource(sm.StartupManager._run_startup_banner)
    assert "self.kernel._deferred_agent_starts = _background_agent_starts" in source


@pytest.mark.asyncio
async def test_shutdown_cancels_the_deferred_starts():
    kernel = _Kernel()
    task = asyncio.create_task(asyncio.sleep(30))
    kernel._deferred_agent_starts.append(task)

    cancelled = await ShutdownManager(kernel)._cancel_pending_startups()

    assert cancelled == 1
    assert task.cancelled()


@pytest.mark.asyncio
async def test_shutdown_ignores_starts_that_already_finished():
    kernel = _Kernel()
    finished = asyncio.create_task(asyncio.sleep(0))
    await finished
    kernel._deferred_agent_starts.append(finished)

    assert await ShutdownManager(kernel)._cancel_pending_startups() == 0
    assert finished.done() and not finished.cancelled()


def test_full_shutdown_cancels_before_it_stops_the_agents():
    source = inspect.getsource(ShutdownManager.full_shutdown)
    assert source.index("_cancel_pending_startups") < source.index("_shutdown_all_agents")

@pytest.mark.asyncio
async def test_a_deferred_agent_that_starts_during_the_wait_keeps_the_boot():
    """The caller must credit the boot a deferred Agent kept alive.

    R7 review (card dcead33a): waiting was implemented, but the caller still
    returned False when a deferred Agent registered a Worker during the wait,
    so runtime_app closed the Workbench API anyway.
    """
    kernel = _Kernel()
    manager = _manager(kernel)

    async def _healthy_after_one_tick():
        await asyncio.sleep(0)
        kernel.runtimes["support"] = object()

    task = asyncio.create_task(_healthy_after_one_tick())
    kernel._deferred_agent_starts.append(task)

    assert await manager._await_first_healthy_deferred() is True
    assert await manager._await_first_healthy_deferred() is True


@pytest.mark.asyncio
async def test_a_wait_that_sees_every_candidate_fail_reports_false():
    kernel = _Kernel()
    manager = _manager(kernel)

    async def _broken():
        await asyncio.sleep(0)
        raise RuntimeError("worker refused")

    for _ in range(2):
        task = asyncio.create_task(_broken())
        task.add_done_callback(lambda t: t.exception())
        kernel._deferred_agent_starts.append(task)

    assert await manager._await_first_healthy_deferred() is False


def test_the_recovered_boot_is_credited_before_the_failure_path():
    source = inspect.getsource(sm.StartupManager.start_initial_agents)
    credited = source.find("if await self._await_first_healthy_deferred():")
    tolerate = source.find("if tolerate_empty:")
    critical = source.find("All agents failed to start")
    assert credited != -1, "the caller must consult the wait result"
    assert -1 not in (tolerate, critical)
    assert credited < tolerate < critical


@pytest.mark.asyncio
async def test_one_hung_deferred_start_does_not_block_a_healthy_one(monkeypatch):
    """A hung deferred start must not hold the boot behind it.

    R8 review (card dcead33a): ``asyncio.wait`` used its default
    ``ALL_COMPLETED`` policy, so a single task that never finished kept the
    caller waiting for the whole budget even after another deferred Agent had
    registered its Worker and decided the boot.
    """
    monkeypatch.setattr(sm, "DEFERRED_AGENT_RECOVERY_WAIT_SECONDS", 2.0)
    kernel = _Kernel()
    manager = _manager(kernel)

    async def _healthy_after_one_tick():
        await asyncio.sleep(0)
        kernel.runtimes["support"] = object()

    healthy = asyncio.create_task(_healthy_after_one_tick())
    hung = asyncio.create_task(asyncio.sleep(3600))
    kernel._deferred_agent_starts.extend([healthy, hung])

    started = asyncio.get_running_loop().time()
    assert await manager._await_first_healthy_deferred() is True
    elapsed = asyncio.get_running_loop().time() - started
    assert elapsed < 0.5, (
        "the wait must return once one deferred Agent is healthy, "
        f"but it took {elapsed:.2f}s of the 2.0s budget"
    )
    hung.cancel()
    with pytest.raises(asyncio.CancelledError):
        await hung


def test_the_wait_returns_after_the_first_completion():
    source = inspect.getsource(sm.StartupManager._await_first_healthy_deferred)
    assert "return_when=asyncio.FIRST_COMPLETED" in source
