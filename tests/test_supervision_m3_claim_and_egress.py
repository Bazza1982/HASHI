"""Supervision M3 (round 7): L3 field semantics and the claim-before-send boundary.

Two review points, each proven against the module that owns it:

* an L3 field must still be the kind of metadata its name promises — a time
  field typed as text, a receipt identifier and the "applied sections" list may
  not carry somebody's sentence;
* the decision to send a queued report and the removal of that report from the
  queue happen at one commit, so a revocation or a second flush cannot
  interleave with the post.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from orchestrator import supervision_privacy as privacy
from orchestrator.supervision import (
    ROLE_MANAGED,
    SupervisionError,
    SupervisionService,
    SupervisionStore,
)

NOW = 1_760_000_000.0


class Recorder:
    """A transport that records what would have left the machine."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.failure: SupervisionError | None = None
        self.during_post = None

    def post_json(self, url, payload, token="", *, timeout):
        if self.failure is not None:
            raise self.failure
        self.calls.append({"url": url, "body": json.loads(json.dumps(payload))})
        hook, self.during_post = self.during_post, None
        if hook is not None:
            hook()
        return 200, {"ok": True}


def offline() -> SupervisionError:
    return SupervisionError("peer_unreachable", "ConnectError: offline", status=502)


@pytest.fixture()
def managed(tmp_path: Path):
    store = SupervisionStore(Path(tmp_path) / "state")

    def mutate(doc):
        doc["role"] = ROLE_MANAGED
        doc["administrator"] = {"endpoint": "http://127.0.0.1:9", "instance": "admin", "paired_at": "t0"}
        doc["switches"]["supervision"] = True
        return {}

    store.transaction("beta", mutate)
    store.self_token = lambda: "token"  # type: ignore[assignment]
    transport = Recorder()
    service = SupervisionService(store, "beta", transport=transport, clock=lambda: NOW)
    return store, service, transport


def queue(store) -> list[dict]:
    return list(store.transaction("beta", lambda doc: list(doc.get("queue") or [])))


def receipt_payload(**overrides):
    payload = {
        "policy_version": 3,
        "ok": True,
        "receipt_id": "9f2a6b1c4d",
        "applied": ["settings", "policy.v3"],
    }
    payload.update(overrides)
    return payload


# --- L3 egress fields -------------------------------------------------------


def test_a_receipt_identifier_that_is_prose_stays_home() -> None:
    kept = privacy.filter_payload("receipt", receipt_payload(), "l3")
    assert kept["receipt_id"] == "9f2a6b1c4d"

    dropped = privacy.filter_payload(
        "receipt", receipt_payload(receipt_id="my note about yesterday's chat"), "l3"
    )
    assert "receipt_id" not in dropped


def test_applied_sections_must_be_labels_not_sentences() -> None:
    kept = privacy.filter_payload(
        "receipt", receipt_payload(applied=["agent", "model"]), "l3"
    )
    assert kept["applied"] == ["agent", "model"]

    dropped = privacy.filter_payload(
        "receipt",
        receipt_payload(applied=["agent", "the chat where he asked about his leg"]),
        "l3",
    )
    assert "applied" not in dropped

    # A tidy label is still a claim: applied items come from the fixed sections,
    # so a section this host cannot write is dropped rather than reported.
    invented = privacy.filter_payload(
        "receipt", receipt_payload(applied=["agent", "widgets"]), "l3"
    )
    assert "applied" not in invented


def test_event_times_must_be_a_timestamp_not_prose() -> None:
    kept = privacy.filter_payload(
        "event",
        {"event": "tool", "at": "1760000000", "finished_at": "1759999999", "count": 2},
        "l3",
    )
    assert kept["at"] == "1760000000"
    assert kept["finished_at"] == "1759999999"

    dropped = privacy.filter_payload(
        "event",
        {
            "event": "tool",
            "at": "yesterday evening",
            "finished_at": "2026-11-01T12:00",
            "count": 2,
        },
        "l3",
    )
    assert "at" not in dropped
    assert "finished_at" not in dropped


# --- claim before send ------------------------------------------------------


def test_a_claimed_report_is_only_leased_while_the_post_is_out(managed) -> None:
    store, service, transport = managed
    transport.failure = offline()
    service.report("event", {"tokens": 5})
    transport.failure = None
    assert len(queue(store)) == 1

    seen: list[int] = []

    def second_flush() -> None:
        # A concurrent flush, running while the first post is in flight.
        seen.append(service.flush_queue()["sent"])
        seen.append(len(queue(store)))

    transport.during_post = second_flush
    receipt = service.flush_queue()

    assert receipt["sent"] == 1
    assert len(transport.calls) == 1, "the same entry was posted twice"
    # The entry stays queued while in flight (so a crash cannot lose it), but the
    # lease keeps the second flush from posting it again.
    assert seen == [0, 1], "the second flush re-posted a leased entry"
    assert queue(store) == [], "a delivered report must leave the queue"


def test_a_failed_post_puts_the_claimed_entry_back(managed) -> None:
    store, service, transport = managed
    transport.failure = offline()
    service.report("event", {"tokens": 7})
    assert len(queue(store)) == 1

    transport.failure = offline()
    receipt = service.flush_queue()
    assert receipt["sent"] == 0
    assert [entry["payload"]["tokens"] for entry in queue(store)] == [7]

    transport.failure = None
    assert service.flush_queue()["sent"] == 1
    assert queue(store) == []


def test_a_revocation_during_the_post_cannot_revive_the_claimed_entry(managed) -> None:
    store, service, transport = managed
    transport.failure = offline()
    service.report("event", {"tokens": 9})
    transport.failure = None

    def revoke() -> None:
        def mutate(doc):
            doc["switches"]["supervision"] = False
            return {}

        store.transaction("beta", mutate)

    transport.during_post = revoke
    service.flush_queue()

    # The entry was claimed before the post, so the revocation that landed
    # meanwhile leaves an empty queue: nothing is resent.
    assert queue(store) == []
    assert len(transport.calls) == 1
