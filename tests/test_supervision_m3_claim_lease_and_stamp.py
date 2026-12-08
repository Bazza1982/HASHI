"""Supervision M3 (round 10): the pairing a report was produced for, and a
claim that leases the entry instead of taking it out of the queue.

Two review points, each proven on the module that owns the decision:

* the queue entry carries the stamp of the pairing the report was *produced*
  for, not the pairing that happens to be current when the write lands, so a
  re-pairing to the same address can no longer launder an old report;
* a claim marks the entry in flight and only leases it, so two flushes cannot
  post it twice and a process that dies between claim and post gets the entry
  back when the lease expires instead of losing it with the queue it was
  removed from.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from orchestrator import supervision as supervision_module
from orchestrator.supervision import (
    ROLE_MANAGED,
    SupervisionError,
    SupervisionService,
    SupervisionStore,
)

# Read through the module so the file still collects against older source and the
# reverse verification fails on behaviour rather than on an import error.
CLAIM_LEASE_SECONDS = getattr(supervision_module, "CLAIM_LEASE_SECONDS", 120.0)
NOW = 1_760_000_000.0
ENDPOINT = "http://127.0.0.1:9"


class Recorder:
    """A transport that records what would have left the machine."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.failure: SupervisionError | None = None

    def post_json(self, url, payload, *, token, timeout):  # type: ignore[no-untyped-def]
        if self.failure is not None:
            raise self.failure
        self.calls.append({"url": url, "body": json.loads(json.dumps(payload))})
        return 200, {"ok": True}


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture()
def managed(tmp_path: Path):
    store = SupervisionStore(Path(tmp_path) / "state")

    def mutate(doc):
        doc["role"] = ROLE_MANAGED
        doc["administrator"] = {
            "endpoint": ENDPOINT,
            "instance": "admin",
            "paired_at": "100.0",
        }
        doc["switches"]["supervision"] = True
        doc["level"] = "l1"
        return {}

    store.transaction("beta", mutate)
    store.self_token = lambda: "token"  # type: ignore[assignment]
    transport = Recorder()
    clock = Clock(NOW)
    service = SupervisionService(store, "beta", transport=transport, clock=clock)
    return store, service, transport, clock


def queued(store) -> list[dict]:
    return list(store.transaction("beta", lambda doc: list(doc.get("queue") or [])))


def enqueue(service, report_id: str, *, origin_stamp: str = "100.0") -> None:
    service._queue_report(  # noqa: SLF001 - the boundary under test
        report_id=report_id,
        kind="heartbeat",
        payload={"event": "ok"},
        level="l1",
        allow_snippet=False,
        pairing=ENDPOINT,
        origin_stamp=origin_stamp,
    )


def test_a_report_keeps_the_stamp_of_the_pairing_it_was_produced_for(managed) -> None:
    store, service, _, _ = managed
    enqueue(service, "r1", origin_stamp="100.0")

    entries = queued(store)
    assert len(entries) == 1
    assert entries[0]["pairing_stamp"] == "100.0"
    assert entries[0]["pairing"] == ENDPOINT


def test_a_late_offline_report_is_not_registered_under_the_new_pairing(managed, monkeypatch):
    store, service, transport, _ = managed

    def change_pairing_then_fail(*_args, **_kwargs):
        def replace(document):
            document["administrator"]["paired_at"] = "200.0"

        store.transaction("beta", replace)
        raise SupervisionError("peer_unreachable", "offline", status=502)

    monkeypatch.setattr(transport, "post_json", change_pairing_then_fail)
    with pytest.raises(SupervisionError) as excinfo:
        service.report("event", {"event": "agent.started"})
    assert excinfo.value.code == "report_not_queued"
    assert queued(store) == []


def test_a_claim_leases_the_entry_instead_of_taking_it_out(managed) -> None:
    store, service, _, clock = managed
    enqueue(service, "r1")
    item = queued(store)[0]

    claim = service._claim_for_send(item, ENDPOINT, "l1")  # noqa: SLF001

    assert claim["claimed"] is True
    entries = queued(store)
    assert [entry["report_id"] for entry in entries] == ["r1"]
    assert entries[0]["claimed_at"] == pytest.approx(clock.now)


def test_a_second_flush_cannot_take_a_leased_entry(managed) -> None:
    store, service, _, _ = managed
    enqueue(service, "r1")
    item = queued(store)[0]
    assert service._claim_for_send(item, ENDPOINT, "l1")["claimed"] is True

    again = service._claim_for_send(item, ENDPOINT, "l1")

    assert again["claimed"] is False
    assert again["missing"] is True
    assert len(queued(store)) == 1


def test_a_claim_left_behind_by_a_dead_process_becomes_claimable_again(managed) -> None:
    store, service, _, clock = managed
    enqueue(service, "r1")
    item = queued(store)[0]
    assert service._claim_for_send(item, ENDPOINT, "l1")["claimed"] is True

    # The process dies between the claim and the post; nothing ever cleared it.
    clock.now += CLAIM_LEASE_SECONDS + 1.0
    recovered = service._claim_for_send(item, ENDPOINT, "l1")

    assert recovered["claimed"] is True
    entries = queued(store)
    assert [entry["report_id"] for entry in entries] == ["r1"]
    assert entries[0]["claimed_at"] == pytest.approx(clock.now)


def test_requeue_releases_the_lease_and_keeps_the_slot(managed) -> None:
    store, service, _, _ = managed
    enqueue(service, "r1")
    enqueue(service, "r2")
    first = queued(store)[0]
    assert service._claim_for_send(first, ENDPOINT, "l1")["claimed"] is True

    service._requeue_for_send(first, ENDPOINT, "l1", 0)  # noqa: SLF001

    entries = queued(store)
    assert [entry["report_id"] for entry in entries] == ["r1", "r2"]
    assert not entries[0].get("claimed_at")
    assert service._claim_for_send(entries[0], ENDPOINT, "l1")["claimed"] is True


def test_a_delivered_report_leaves_the_queue_once(managed) -> None:
    store, service, transport, _ = managed
    enqueue(service, "r1")

    receipt = service.flush_queue()

    assert receipt["sent"] == 1
    assert len(transport.calls) == 1
    assert queued(store) == []


def test_the_lease_survives_a_reload(managed) -> None:
    store, service, _, timer = managed
    enqueue(service, "r1")
    item = queued(store)[0]
    assert service._claim_for_send(item, ENDPOINT, "l1")["claimed"] is True

    # A reload is exactly what a restarting process does before it resumes.
    entries = queued(store)

    assert entries[0]["claimed_at"] == pytest.approx(timer.now)
    assert service._claim_for_send(entries[0], ENDPOINT, "l1")["claimed"] is False
