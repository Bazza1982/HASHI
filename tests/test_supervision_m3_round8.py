"""Supervision M3 (round 8): the queue claim, the requeue and the L2/occurrence chain.

Each case is written against the module that owns the decision, so the same
defect reproduces in isolation:

* a claim only takes an entry that is still in the revision it is committing,
  and a failed post puts it back where it came from only while the pairing and
  the authorisation that produced it are still in force;
* the snippet the administrator authorised reaches the queue (the enqueue path
  used to re-project without that authorisation);
* a replayed report is summarised by when it happened, read from the envelope,
  not by when it landed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from orchestrator import supervision_privacy as privacy
from orchestrator.supervision import (
    ROLE_MANAGED,
    SupervisionService,
    SupervisionStore,
)

NOW = 1_760_000_000.0
ENDPOINT = "http://127.0.0.1:9"


class Recorder:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.failure = None

    def post_json(self, url, payload, token="", *, timeout):
        if self.failure is not None:
            raise self.failure
        self.calls.append({"url": url, "body": json.loads(json.dumps(payload))})
        return 200, {"ok": True}


@pytest.fixture()
def l2_managed(tmp_path: Path):
    store = SupervisionStore(Path(tmp_path) / "state")

    def mutate(doc):
        doc["role"] = ROLE_MANAGED
        doc["administrator"] = {"endpoint": ENDPOINT, "instance": "admin", "paired_at": "t0"}
        doc["switches"]["supervision"] = True
        doc["level"] = "l2"
        doc["snippets"] = True
        return {}

    store.transaction("beta", mutate)
    store.self_token = lambda: "token"  # type: ignore[assignment]
    transport = Recorder()
    service = SupervisionService(store, "beta", transport=transport, clock=lambda: NOW)
    return store, service, transport


def queued(store) -> list[dict]:
    return list(store.transaction("beta", lambda doc: list(doc.get("queue") or [])))


def violation(**overrides):
    payload = {
        "policy_version": 3,
        "ok": False,
        "event": "policy.violation",
        "status": "blocked",
        "agent": "hermes",
        "violations": ["self_harm"],
        "violation_snippet": "he said he could not sleep",
    }
    payload.update(overrides)
    return payload


# 1 -- the authorised snippet must survive the enqueue projection -----------


def test_the_authorised_l2_snippet_reaches_the_queue(l2_managed) -> None:
    store, service, _ = l2_managed
    filtered = privacy.filter_payload("event", violation(), "l2", allow_snippet=True)

    service._queue_report(
        "event",
        "report-snippet",
        filtered,
        "l2",
        allow_snippet=True,
        pairing=ENDPOINT,
        origin_stamp="t0",
        snippet_generation=store.load("beta")["snippet_generation"],
    )

    entry = queued(store)[0]["payload"]
    assert any(name in entry for name in privacy.SNIPPET_KEYS), entry


def test_a_queue_entry_keeps_the_snippet_only_when_it_was_authorised(l2_managed) -> None:
    store, service, _ = l2_managed
    filtered = privacy.filter_payload("event", violation(), "l2", allow_snippet=True)

    service._queue_report(
        "event", "report-no-snippet", filtered, "l2", allow_snippet=False, pairing=ENDPOINT, origin_stamp="t0",
    )

    entry = queued(store)[0]["payload"]
    assert not any(name in entry for name in privacy.SNIPPET_KEYS), entry


# 2 -- the claim is single-shot and re-checked inside its own commit --------


def test_a_second_claim_of_the_same_report_is_refused(l2_managed) -> None:
    store, service, _ = l2_managed
    service._queue_report(
        "receipt", "report-once", {"policy_version": 3, "ok": True}, "l3", pairing=ENDPOINT, origin_stamp="t0",
    )
    item = queued(store)[0]

    first = service._claim_for_send(item, ENDPOINT, "l3")
    second = service._claim_for_send(item, ENDPOINT, "l3")

    assert first["claimed"] is True
    assert second["claimed"] is False and second["missing"] is True
    # A claim leases the entry instead of removing it, so a crash between the
    # claim and the post can still recover it.
    assert [entry["report_id"] for entry in queued(store)] == ["report-once"]


def test_a_failed_post_only_requeues_while_the_pairing_still_holds(l2_managed) -> None:
    store, service, _ = l2_managed
    service._queue_report(
        "receipt", "report-revoked", {"policy_version": 3, "ok": True}, "l3", pairing=ENDPOINT, origin_stamp="t0",
    )
    item = queued(store)[0]
    claim = service._claim_for_send(item, ENDPOINT, "l3")
    assert claim["claimed"] is True

    def revoke(doc):
        doc["switches"]["supervision"] = False
        return {}

    store.transaction("beta", revoke)
    service._requeue_for_send(item, ENDPOINT, "l3", int(claim["position"]))

    assert queued(store) == []


def test_requeueing_keeps_the_order_the_reports_were_queued_in(l2_managed) -> None:
    store, service, _ = l2_managed
    for index in range(3):
        service._queue_report(
            "receipt",
            f"report-{index}",
            {"policy_version": 3, "ok": True, "count": index},
            "l3",
            pairing=ENDPOINT,
            origin_stamp="t0",
        )
    order = [entry["report_id"] for entry in queued(store)]
    assert order == ["report-0", "report-1", "report-2"]

    middle = queued(store)[1]
    claim = service._claim_for_send(middle, ENDPOINT, "l3")
    service._requeue_for_send(middle, ENDPOINT, "l3", int(claim["position"]))

    assert [entry["report_id"] for entry in queued(store)] == order


# 3 -- a replayed report is summarised by when it happened -----------------


def test_a_replay_outside_the_daily_window_is_judged_by_its_envelope_time(
    tmp_path: Path, l2_managed
) -> None:
    store, service, transport = l2_managed
    admin_store = SupervisionStore(Path(tmp_path) / "admin")
    admin_service = SupervisionService(
        admin_store, "admin", transport=transport, clock=lambda: NOW
    )

    def admin_doc(doc):
        doc["role"] = "administrator"
        doc["switches"]["supervision"] = True
        doc["managed"]["beta"] = {"instance": "beta", "paired_at": "t0"}
        return {}

    admin_store.transaction("admin", admin_doc)
    admin_store.load_credentials = lambda: {"peers": {"beta": {"token": "tok-beta"}}}  # type: ignore[assignment]

    body = {
        "instance": "beta",
        "kind": "event",
        "report_id": "r-1",
        "sent_at_epoch": NOW,
        "occurred_at_epoch": int(NOW) - 30 * 3600,
        "payload": {"event": "agent.started", "agent": "hermes"},
    }
    assert admin_service.peer_report("tok-beta", body)["ok"] is True

    daily = admin_service.summary(86400)
    weekly = admin_service.summary(7 * 86400)
    assert daily["received"].get("event", 0) == 0, daily["received"]
    assert weekly["received"]["event"] == 1, weekly["received"]
