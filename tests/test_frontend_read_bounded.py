"""Frontend feed/activity reads must not run on (or block) the event loop."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import orchestrator.frontend_database as frontend_database
from orchestrator.request_activity import RequestActivityStore
from orchestrator.session_store import SessionStore
from orchestrator.workbench_api import WorkbenchApiServer


OWNER = "user:7"


def _server(tmp_path: Path, *, store=None, activity_store=None):
    server = WorkbenchApiServer.__new__(WorkbenchApiServer)
    server._runtime_map = lambda: {
        "akane": SimpleNamespace(request_activity=activity_store or RequestActivityStore())
    }
    server.global_config = SimpleNamespace(
        instance_id="HASHI1", authorized_id=7, deployment_profile="personal"
    )
    server.session_store = store or SessionStore(
        tmp_path / "sessions.sqlite3", instance_id="HASHI1"
    )
    return server


def _seeded(tmp_path: Path):
    server = _server(tmp_path)
    session = server.session_store.ensure_default_session(
        owner_id=OWNER, agent_id="akane"
    )
    server.session_store.accept_run(
        session_id=session["session_id"],
        owner_id=OWNER,
        agent_id="akane",
        request_id="req-bounded",
        text="hello",
        source="api",
        idempotency_key="bounded-feed",
    )
    return server, session


def _feed_request(session_id: str):
    return SimpleNamespace(
        match_info={"session_id": session_id},
        query={"client_id": "default"},
        headers={},
    )


def _hold_store_lock(store: SessionStore, seconds: float):
    """Stand in for one long writer transaction holding the process-wide lock."""

    def hold() -> None:
        with store._lock:
            time.sleep(seconds)

    worker = threading.Thread(target=hold, daemon=True)
    worker.start()
    return worker


async def _max_heartbeat_gap(seconds: float) -> float:
    """Largest delay between two tight loop ticks while work is in flight."""

    worst = 0.0
    previous = time.monotonic()
    deadline = previous + seconds
    while time.monotonic() < deadline:
        await asyncio.sleep(0.01)
        now = time.monotonic()
        worst = max(worst, now - previous)
        previous = now
    return worst


@pytest.mark.asyncio
async def test_feed_read_keeps_event_loop_responsive_under_store_lock(tmp_path: Path):
    server, session = _seeded(tmp_path)
    writer = _hold_store_lock(server.session_store, 0.8)
    await asyncio.sleep(0.05)

    heartbeat = asyncio.create_task(_max_heartbeat_gap(1.2))
    await asyncio.sleep(0.05)  # let the heartbeat establish its baseline
    started = time.monotonic()
    response = await server.handle_v2_frontend_feed(_feed_request(session["session_id"]))
    elapsed = time.monotonic() - started
    gap = await heartbeat
    writer.join()

    assert response.status == 200
    assert json.loads(response.text)["ok"] is True
    # The read itself waits for the writer, but the loop must stay alive.
    assert gap < 0.25, f"event loop blocked for {gap:.3f}s"
    assert elapsed >= 0.4


@pytest.mark.asyncio
async def test_activity_read_keeps_event_loop_responsive_under_store_lock(tmp_path: Path):
    server, _session = _seeded(tmp_path)
    writer = _hold_store_lock(server.session_store, 0.8)
    await asyncio.sleep(0.05)

    heartbeat = asyncio.create_task(_max_heartbeat_gap(1.2))
    await asyncio.sleep(0.05)  # let the heartbeat establish its baseline
    response = await server.handle_request_activity(
        SimpleNamespace(
            match_info={"name": "akane", "request_id": "req-bounded"},
            query={},
        )
    )
    gap = await heartbeat
    writer.join()

    assert response.status in {200, 404}
    assert gap < 0.25, f"event loop blocked for {gap:.3f}s"


@pytest.mark.asyncio
async def test_feed_reports_bounded_capacity_instead_of_hanging(
    tmp_path: Path, monkeypatch
):
    server, session = _seeded(tmp_path)
    exhausted = threading.BoundedSemaphore(1)
    exhausted.acquire()
    monkeypatch.setattr(frontend_database, "_SLOTS", exhausted)

    response = await server.handle_v2_frontend_feed(_feed_request(session["session_id"]))
    payload = json.loads(response.text)

    assert response.status == 503
    assert payload["error_code"] == "frontend_read_busy"
    assert response.headers["Retry-After"] == "1"


@pytest.mark.asyncio
async def test_activity_reports_bounded_capacity_instead_of_hanging(
    tmp_path: Path, monkeypatch
):
    server, _session = _seeded(tmp_path)
    exhausted = threading.BoundedSemaphore(1)
    exhausted.acquire()
    monkeypatch.setattr(frontend_database, "_SLOTS", exhausted)

    response = await server.handle_request_activity(
        SimpleNamespace(
            match_info={"name": "akane", "request_id": "req-bounded"},
            query={},
        )
    )
    payload = json.loads(response.text)

    assert response.status == 503
    assert payload["error_code"] == "frontend_read_busy"
# HASHI-Fingerprint: hfp_30889fa36cf94a559c46ceabc2e9c151
