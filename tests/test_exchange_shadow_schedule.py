"""A public Exchange delivery for a Shadow agent must reach that agent's inbox.

The schedule path demanded a live runtime for every recipient.  A Shadow agent
runs no Worker of its own, so after a restart its delivery looped: claimed,
rejected as ``ExchangeIngressUnavailable``, released back to ``accepted``, and
retried by the recovery scanner forever while the sender saw a 503.

The fix writes Shadow deliveries straight into the inbox before the runtime
gate.  These cases drive the real ingress service (real inbox store, real
config files) with a runtime that disappears between accept and schedule, which
is the production sequence.
"""

import asyncio
import json
import time
from uuid import uuid4

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from orchestrator.exchange_ingress import (
    ExchangeInbox,
    ExchangeIngressService,
    ExchangeIngressUnavailable,
)
from orchestrator.exchange_shadow import deliver_shadow_inbox
from orchestrator.session_store import SessionStore
from orchestrator.workbench_api import WorkbenchApiServer
from remote.exchange_transport import ExchangeTransport, SCHEDULE_CONCURRENCY
from tests.test_exchange_ingress import _configure, _delivery, _evidence


class _Runtime:
    startup_success = True

    async def enqueue_api_text(self, text, **kwargs):  # pragma: no cover - not reached
        raise AssertionError("a Shadow delivery must not start a run")

    async def enqueue_api_text_blocking(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("a Shadow delivery must not start a run")


def _set_agent_backend(root, *, backend, allowed, extra=None):
    """Rewrite the configured agent row used by ``_delivery()``."""

    path = root / "agents.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    rows = document.setdefault("agents", [])
    for row in rows:
        if str(row.get("name") or "") == "reviewer":
            row["active_backend"] = backend
            row["allowed_backends"] = allowed
            row["extra"] = dict(extra or {})
            break
    else:  # pragma: no cover - the shared fixture always configures this agent
        raise AssertionError("reviewer row missing from the shared fixture")
    path.write_text(json.dumps(document), encoding="utf-8")


def _listen(inbox) -> None:
    """Stand in for a working Shadow watcher: it publishes a live marker."""
    inbox.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    (inbox / ".presence.json").write_text(
        json.dumps({"state": "processing", "updated_at": stamp}), encoding="utf-8"
    )


def _shadow_ingress(tmp_path):
    inbox = tmp_path / "workspaces" / "reviewer" / "inbox"
    _listen(inbox)
    _configure(tmp_path)
    _set_agent_backend(
        tmp_path,
        backend="shadow",
        allowed=[{"engine": "shadow"}],
        extra={"inbox_dir": str(inbox)},
    )
    delivery = _delivery()
    prompt, evidence = _evidence(tmp_path, delivery)
    runtimes = {"reviewer": _Runtime()}
    service = ExchangeIngressService(
        hashi_root=tmp_path,
        runtime_map=lambda: dict(runtimes),
        session_store=SessionStore(
            tmp_path / "state" / "sessions.sqlite3",
            instance_id="HASHI2",
        ),
    )
    return service, delivery, prompt, evidence, runtimes, inbox


def test_a_shadow_delivery_reaches_the_inbox_without_a_runtime(tmp_path):
    service, delivery, prompt, evidence, runtimes, inbox = _shadow_ingress(tmp_path)

    accepted = service.accept(evidence=evidence, prompt=prompt)
    assert accepted.state == "accepted"

    # The Worker restarted: the recipient runtime is gone, as in production.
    runtimes.clear()

    started = time.monotonic()
    scheduled = asyncio.run(service.schedule(evidence=evidence, prompt=prompt))
    elapsed = time.monotonic() - started

    assert scheduled.state == "scheduled"
    assert getattr(scheduled, "run_id", None) is None
    assert getattr(scheduled, "session_id", None) is None
    assert scheduled.delivery == {}
    assert service.inbox.get(accepted.inbox_key).delivery == {}
    assert elapsed < 2.0, f"inbox write took {elapsed:.2f}s"

    files = sorted(inbox.glob("message_*.md"))
    assert len(files) == 1
    body = files[0].read_text(encoding="utf-8")
    assert body.startswith("---")
    assert str(delivery["message_id"]) in body
    assert "agent: \"reviewer\"" in body


def test_a_retried_shadow_delivery_does_not_add_a_second_file(tmp_path):
    service, delivery, prompt, evidence, runtimes, inbox = _shadow_ingress(tmp_path)
    service.accept(evidence=evidence, prompt=prompt)
    runtimes.clear()

    first = deliver_shadow_inbox(tmp_path, delivery, prompt)
    second = deliver_shadow_inbox(tmp_path, delivery, prompt)

    assert first is not None and first == second
    assert len(list(inbox.glob("message_*.md"))) == 1


def test_an_agent_with_a_runtime_backend_keeps_the_existing_rejection(tmp_path):
    _configure(tmp_path)
    _set_agent_backend(
        tmp_path,
        backend="her-v2",
        allowed=[{"engine": "her-v2"}],
    )
    delivery = _delivery()
    prompt, evidence = _evidence(tmp_path, delivery)
    runtimes = {"reviewer": _Runtime()}
    service = ExchangeIngressService(
        hashi_root=tmp_path,
        runtime_map=lambda: dict(runtimes),
        session_store=SessionStore(
            tmp_path / "state" / "sessions.sqlite3",
            instance_id="HASHI2",
        ),
    )
    service.accept(evidence=evidence, prompt=prompt)
    runtimes.clear()

    with pytest.raises(ExchangeIngressUnavailable):
        asyncio.run(service.schedule(evidence=evidence, prompt=prompt))

    assert not (tmp_path / "workspaces").exists()


def _exchange_api(service):
    api = WorkbenchApiServer.__new__(WorkbenchApiServer)
    api._exchange_ingress = service
    return api


async def test_startup_recovers_a_queued_run_behind_legacy_shadow_receipts(tmp_path):
    service, _, _, _, runtimes, shadow_inbox = _shadow_ingress(tmp_path)
    config = tmp_path / "agents.json"
    document = json.loads(config.read_text(encoding="utf-8"))
    document["agents"].append({"name": "runtime", "is_active": True})
    document["exchange"]["published_agents"].append("runtime")
    config.write_text(json.dumps(document), encoding="utf-8")

    class Runtime:
        def __init__(self, store):
            self.store = store
            self.accepted = []

        async def enqueue_api_text(self, text, *, source, request_metadata, idempotency_key, **_kwargs):
            accepted = self.store.accept_run(
                session_id=request_metadata["session_id"], owner_id=request_metadata["owner_id"],
                agent_id="runtime", request_id=f"request_{uuid4().hex}", text=text,
                source=source, idempotency_key=idempotency_key,
            )
            self.accepted.append(accepted)
            return accepted.request_id

    runtimes["runtime"] = Runtime(service.session_store)
    api = _exchange_api(service)
    app = web.Application()
    app.router.add_post("/api/bridge/exchange/accept", api.handle_exchange_accept)
    app.router.add_post("/api/bridge/exchange/schedule", api.handle_exchange_schedule)
    legacy = []

    async with TestClient(TestServer(app)) as client:
        for index in range(101):
            delivery = _delivery()
            delivery.update(message_id=f"legacy_batch_{index}", delivery_id=f"legacy_delivery_{index}")
            if index == 100:
                delivery["recipient"].update(agent_id="runtime", address="runtime@server.barry")
            prompt, evidence = _evidence(tmp_path, delivery)
            payload = {"prompt": prompt, "connector_evidence": evidence}
            response = await client.post("/api/bridge/exchange/accept", json=payload)
            assert response.status == 200, await response.text()
            key = (await response.json())["inbox_key"]
            if index < 100:
                name = deliver_shadow_inbox(tmp_path, delivery, prompt, identity=key)
                assert name is not None
                # Older workers committed a file receipt without clearing the body.
                legacy.append(service.inbox.mark_scheduled(
                    key, request_id=name, run_id=None, session_id=None, message_id=name,
                ))
                if index == 0:
                    first_payload = payload
            else:
                response = await client.post("/api/bridge/exchange/schedule", json=payload)
                assert response.status == 200, await response.text()
                queued = service.inbox.get(key)

    original = runtimes["runtime"].accepted[0]
    assert queued.run_id == original.run_id
    assert service.session_store.get_run_by_request(original.request_id)["state"] == "queued"
    assert len(list(shadow_inbox.glob("message_*.md"))) == 100
    assert legacy[0].delivery

    restarted_store = SessionStore(tmp_path / "state" / "sessions.sqlite3", instance_id="HASHI2")
    runtime = Runtime(restarted_store)
    restarted = ExchangeIngressService(
        hashi_root=tmp_path, runtime_map=lambda: {"runtime": runtime}, session_store=restarted_store,
    )
    recovered = await restarted.recover_pending(recover_scheduled=True)
    assert [row.inbox_key for row in recovered] == [queued.inbox_key]
    assert len(runtime.accepted) == 1
    replay = runtime.accepted[0]
    assert replay.replayed
    assert (replay.request_id, replay.run_id, replay.message_id) == (
        original.request_id, original.run_id, original.message_id,
    )
    assert restarted.inbox.get(queued.inbox_key).delivery == queued.delivery
    assert [row.inbox_key for row in restarted.inbox.scheduled()] == [queued.inbox_key]

    shadow_replay = {"evidence": first_payload["connector_evidence"], "prompt": first_payload["prompt"]}
    replayed = await restarted.accept_async(**shadow_replay)
    assert replayed.replayed and replayed.inbox_key == legacy[0].inbox_key
    assert replayed.payload_digest == legacy[0].payload_digest
    assert replayed.state == "scheduled" and replayed.delivery == {}
    assert (await restarted.schedule(**shadow_replay)).request_id == legacy[0].request_id
    assert len(list(shadow_inbox.glob("message_*.md"))) == 100
    assert restarted.inbox.purge(now=legacy[0].updated_at + 31 * 24 * 60 * 60) == 100
    assert restarted.inbox.get(queued.inbox_key) is not None


async def test_default_recovery_batch_rotates_past_a_full_batch_of_offline_shadows(tmp_path):
    service, _, _, _, _, online = _shadow_ingress(tmp_path)
    offline = tmp_path / "workspaces" / "offline" / "inbox"
    config = tmp_path / "agents.json"
    document = json.loads(config.read_text(encoding="utf-8"))
    document["agents"].append({
        **document["agents"][0], "name": "offline", "extra": {"inbox_dir": str(offline)},
    })
    document["exchange"]["published_agents"].append("offline")
    config.write_text(json.dumps(document), encoding="utf-8")
    api = _exchange_api(service)
    app = web.Application()
    app.router.add_post("/api/bridge/exchange/accept", api.handle_exchange_accept)

    async with TestClient(TestServer(app)) as client:
        for index in range(101):
            delivery = _delivery()
            delivery.update(message_id=f"message_{index}", delivery_id=f"delivery_{index}")
            if index < 100:
                delivery["recipient"].update(agent_id="offline", address="offline@server.barry")
            prompt, evidence = _evidence(tmp_path, delivery)
            response = await client.post("/api/bridge/exchange/accept", json={
                "prompt": prompt, "connector_evidence": evidence,
            })
            assert response.status == 200, await response.text()
            last_key = (await response.json())["inbox_key"]

    assert await service.recover_pending() == []
    assert service.inbox.get(last_key).state == "accepted"
    service.inbox = ExchangeInbox(service.inbox.path)
    assert [record.inbox_key for record in await service.recover_pending()] == [last_key]
    assert service.inbox.get(last_key).state == "scheduled"
    assert len(list(online.glob("message_*.md"))) == 1
    assert not list(offline.glob("message_*.md"))

    _listen(offline)
    assert len(await service.recover_pending()) == 100
    assert await service.recover_pending() == []
    assert len(list(offline.glob("message_*.md"))) == 100
    assert len(list(online.glob("message_*.md"))) == 1


async def test_saturated_transport_acks_every_durable_row_without_parking_schedule_tasks(tmp_path):
    service, _, _, _, _, inbox = _shadow_ingress(tmp_path)
    api = _exchange_api(service)
    app = web.Application()
    app.router.add_post("/api/bridge/exchange/accept", api.handle_exchange_accept)
    release = asyncio.Event()
    saturated = asyncio.Event()
    requests = 0

    async def hold_schedule(request):
        nonlocal requests
        requests += 1
        if requests == SCHEDULE_CONCURRENCY:
            saturated.set()
        await release.wait()
        return await api.handle_exchange_schedule(request)

    app.router.add_post("/api/bridge/exchange/schedule", hold_schedule)
    async with TestClient(TestServer(app)) as client:
        transport = ExchangeTransport(
            hashi_root=tmp_path, instance_info={"instance_id": "HASHI2"},
            workbench_port=client.server.port,
        )
        transport._welcome = {"epoch": "epoch_1", "actor_id": "actor_barry", "instance_address": "server.barry"}
        acks = []

        async def send_frame(_ws, frame):
            acks.append(frame)

        transport._send_frame = send_frame
        try:
            for index in range(24):
                delivery = _delivery()
                delivery.update(message_id=f"message_{index}", delivery_id=f"delivery_{index}")
                await asyncio.wait_for(transport._accept_ack_schedule(None, delivery), timeout=3)
            await asyncio.wait_for(saturated.wait(), timeout=3)
            assert [(ack["message_id"], ack["status"]) for ack in acks] == [
                (f"message_{index}", "delivered") for index in range(24)
            ]
            assert len(service.inbox.pending()) == 24
            assert len(transport._schedule_tasks) == SCHEDULE_CONCURRENCY
            release.set()
            await asyncio.gather(*transport._schedule_tasks)
        finally:
            release.set()
            tasks = tuple(transport._schedule_tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    assert requests == SCHEDULE_CONCURRENCY
    assert len(await service.recover_pending()) == 24 - SCHEDULE_CONCURRENCY
    assert service.inbox.pending() == []
    assert len(list(inbox.glob("message_*.md"))) == 24
