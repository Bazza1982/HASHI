"""A local stop or pause failure must not veto the whole hot replacement."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from orchestrator import runtime_app_host
from orchestrator.runtime_app_host import RuntimeAppHost


class _Ingress:
    def __init__(self, *, stalls: bool) -> None:
        self.stalls = stalls
        self.calls = 0
        self.paused = asyncio.Event()

    async def pause(self):
        self.calls += 1
        if self.stalls:
            await asyncio.Event().wait()
        self.paused.set()


class _Worker:
    def __init__(self, *, fails: bool) -> None:
        self.fails = fails
        self.calls = 0

    async def call(self, method, params=None, **_kwargs):
        self.calls += 1
        if method == "worker.quiesce" and self.fails:
            raise TimeoutError("worker did not drain")
        return {"ok": True}


class _Handle:
    def __init__(self, name: str, worker: _Worker) -> None:
        self.name = name
        self.worker = worker
        self.cutover_calls = 0

    async def begin_cutover(self):
        self.cutover_calls += 1
        return self.worker


def _app(*, whatsapp=None, ingresses=None, runtimes=(), stop_result=(True, "")):
    async def stop_whatsapp_transport(persist_enabled=False):
        assert persist_enabled is False
        return stop_result

    return SimpleNamespace(
        _restart_request=None,
        reboot_manager=SimpleNamespace(active_operation=None),
        _startup_tasks={},
        _handoff_draining=False,
        _handoff_requests=0,
        api_gateway=SimpleNamespace(_active_requests={}, _accepting_requests=True),
        background_job_manager=SimpleNamespace(_monitor_tasks={}),
        function_workers=SimpleNamespace(_telegram_ingress=dict(ingresses or {})),
        runtimes=list(runtimes),
        whatsapp=whatsapp,
        stop_whatsapp_transport=stop_whatsapp_transport,
    )


def _host(app):
    host = RuntimeAppHost(None, {})
    host.app = app
    host.task = asyncio.create_task(asyncio.Event().wait())
    return host


def _snapshot(runtimes):
    return {"agents": [handle.name for handle in runtimes]}


@pytest.mark.asyncio
async def test_a_whatsapp_transport_that_will_not_stop_is_only_logged(monkeypatch):
    app = _app(
        whatsapp=SimpleNamespace(),
        stop_result=(False, "whatsapp transport refused to stop"),
    )
    host = _host(app)
    monkeypatch.setattr(
        runtime_app_host.runtime_handoff, "snapshot", lambda _app, **_kwargs: _snapshot(_app.runtimes)
    )
    try:
        handoff = await asyncio.wait_for(host.quiesce(), timeout=1)
        assert handoff["agents"] == []
        assert handoff["serving_agents"] == []
        assert host.whatsapp_paused is True
        assert app._handoff_draining is True
    finally:
        host.task.cancel()
        await asyncio.gather(host.task, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_stalled_telegram_pause_is_skipped_not_fatal(monkeypatch):
    stalled = _Ingress(stalls=True)
    healthy = _Ingress(stalls=False)
    app = _app(ingresses={"zelda": stalled, "sunny": healthy})
    host = _host(app)
    monkeypatch.setattr(runtime_app_host, "INGRESS_PAUSE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(
        runtime_app_host.runtime_handoff, "snapshot", lambda _app, **_kwargs: _snapshot(_app.runtimes)
    )
    try:
        await asyncio.wait_for(host.quiesce(), timeout=1)
        assert stalled.calls == 1
        assert healthy.paused.is_set()
        assert host.ingress == [healthy]
    finally:
        host.task.cancel()
        await asyncio.gather(host.task, return_exceptions=True)


@pytest.mark.asyncio
async def test_one_worker_that_will_not_quiesce_still_yields_a_handoff(monkeypatch):
    healthy_worker = _Worker(fails=False)
    failing_worker = _Worker(fails=True)
    handles = [_Handle("zelda", healthy_worker), _Handle("sunny", failing_worker)]
    app = _app(runtimes=handles)
    host = _host(app)
    monkeypatch.setattr(
        runtime_app_host.runtime_handoff, "snapshot", lambda _app, **_kwargs: _snapshot(_app.runtimes)
    )
    try:
        handoff = await asyncio.wait_for(host.quiesce(), timeout=1)
        assert handoff["agents"] == ["zelda", "sunny"]
        # The serving baseline decides the candidate, not the retry list.
        assert handoff["serving_agents"] == ["sunny", "zelda"]
        assert healthy_worker.calls == 1
        assert failing_worker.calls == 1
        # The failed Worker stays owned so resume() can still reach and restore it.
        assert [handle.name for handle, _client in host.quiesced] == ["zelda", "sunny"]
    finally:
        host.task.cancel()
        await asyncio.gather(host.task, return_exceptions=True)
