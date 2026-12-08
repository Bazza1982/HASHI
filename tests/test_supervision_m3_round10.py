"""Supervision M3 (round 10): a re-pairing generation and a replayed occurrence.

Two defects, both in the owner module:

* an entry queued under an older pairing generation at the *same* address was
  judged 'temporary' and stopped the whole queue, so the freshly paired
  reports behind it never left;
* the receiver required ``type(occurred) is int``, so the float epoch the
  offline queue sends was replaced by the arrival time.
"""

from __future__ import annotations

import json
from pathlib import Path

from orchestrator.supervision import (
    ROLE_ADMINISTRATOR,
    ROLE_MANAGED,
    SupervisionService,
    SupervisionStore,
)
from orchestrator import supervision_privacy as privacy

NOW = 1_760_000_000.0
ENDPOINT = "http://127.0.0.1:9"


class Recorder:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def post_json(self, url, payload, token="", *, timeout):
        self.calls.append({"url": url, "body": json.loads(json.dumps(payload))})
        return 200, {"ok": True}


def _managed(tmp_path: Path):
    store = SupervisionStore(tmp_path / "state")

    def seed(doc):
        doc["role"] = ROLE_MANAGED
        doc["administrator"] = {
            "endpoint": ENDPOINT,
            "instance": "admin",
            "paired_at": "t0",
        }
        doc["switches"]["supervision"] = True
        doc["level"] = "l3"
        doc["snippets"] = False
        return {}

    store.transaction("beta", seed)
    store.self_token = lambda: "token"  # type: ignore[assignment]
    transport = Recorder()
    service = SupervisionService(store, "beta", transport=transport, clock=lambda: NOW)
    return store, service, transport


def _queue(service, report_id: str, stamp: str) -> None:
    filtered = privacy.filter_payload("event", {"event": "policy_event", "count": 1}, "l3")
    depth = service._queue_report(
        "event",
        report_id,
        filtered,
        "l3",
        pairing=ENDPOINT,
        origin_stamp=stamp,
    )
    assert depth >= 1


def test_an_entry_from_the_old_pairing_never_blocks_the_new_queue(tmp_path: Path) -> None:
    store, service, transport = _managed(tmp_path)
    _queue(service, "old-generation", "t0")

    def repair(doc):
        # Same address, new pairing generation: the old entries belong to a
        # pairing that no longer exists.
        doc["administrator"]["paired_at"] = "t1"
        return {}

    store.transaction("beta", repair)
    _queue(service, "new-generation", "t1")

    result = service.flush_queue()

    sent = [call["body"]["report_id"] for call in transport.calls]
    assert sent == ["new-generation"], sent
    assert not result.get("remaining"), result
    assert not result.get("blocked"), result


def test_a_replayed_float_occurrence_is_not_overwritten_by_arrival(tmp_path: Path) -> None:
    store = SupervisionStore(tmp_path / "state")

    def seed(doc):
        doc["role"] = ROLE_ADMINISTRATOR
        doc["switches"]["supervision"] = True
        doc["managed"]["alpha"] = {
            "endpoint": ENDPOINT,
            "instance": "alpha",
            "health": "online",
            "seen_reports": [],
            "last_report_at": "",
        }
        return {}

    def peers(doc):
        doc.setdefault("peers", {})["alpha"] = {"token": "tok", "endpoint": ENDPOINT}
        return {}

    store.transaction("admin", seed)
    store.update_credentials(peers)
    store.self_token = lambda: "token"  # type: ignore[assignment]
    service = SupervisionService(store, "admin", transport=Recorder(), clock=lambda: NOW)

    occurred = NOW - 7_200.5  # what the offline queue actually sends: a float
    service.peer_report(
        "tok",
        {
            "instance": "alpha",
            "kind": "event",
            "report_id": "replayed-1",
            "sent_at_epoch": NOW + 60.0,
            "occurred_at_epoch": occurred,
            "payload": {"event": "task.completed", "count": 2},
        },
    )

    received = service._load().get("received") or []
    assert len(received) == 1, received
    assert received[0]["occurred_at"] == int(occurred), received[0]
    assert received[0]["occurred_at"] != int(NOW), received[0]
