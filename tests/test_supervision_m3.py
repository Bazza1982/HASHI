"""Supervision M3: local L1/L2/L3 filtering, a bounded offline queue, summaries.

No HTTP listener is started: the service is the unit under test and its transport
is a recorder, so a report's *filtered* payload can be asserted byte for byte.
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

NOW = 1_000_000.0


class Recorder:
    """A transport that records what would have left the machine."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.failure: SupervisionError | None = None

    def post_json(self, url, payload, token="", *, timeout):
        self.calls.append({"url": url, "body": json.loads(json.dumps(payload)), "token": token})
        if self.failure is not None:
            raise self.failure
        return 200, {"ok": True, "instance": "admin"}

    def last_payload(self) -> dict:
        return self.calls[-1]["body"]["payload"]

    def last_body(self) -> str:
        return json.dumps(self.calls[-1]["body"])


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
    # The credential document belongs to M1's pairing; this unit only needs the
    # token that travels with a report.
    store.self_token = lambda: "token"  # type: ignore[assignment]
    transport = Recorder()
    service = SupervisionService(store, "beta", transport=transport, clock=lambda: NOW)
    return store, service, transport


def queued(store: SupervisionStore) -> list[dict]:
    return list(store.load("beta")["queue"])


# -- the pure filter ------------------------------------------------------


def test_l3_keeps_measurements_and_drops_content() -> None:
    payload = {
        "model": "gpt-small",
        "tokens": 12,
        "cost_usd": 0.1,
        "agent": "helper",
        "tool": "bash",
        "text": "the private conversation",
        "prompt": "the private prompt",
        "path": "C:/Users/secret/notes.txt",
        "args": {"query": "secret"},
    }

    assert privacy.filter_payload("event", payload, "l3") == {
        "model": "gpt-small",
        "tokens": 12,
        "cost_usd": 0.1,
    }


def test_l2_adds_names_and_only_ships_a_snippet_when_authorised() -> None:
    payload = {"agent": "helper", "tool": "bash", "snippet": "rude words", "text": "chat"}

    assert privacy.filter_payload("event", payload, "l2") == {"agent": "helper", "tool": "bash"}

    authorised = privacy.filter_payload("event", payload, "l2", allow_snippet=True)
    assert authorised["snippet"] == "rude words"
    assert "text" not in authorised


def test_l1_ships_the_full_report() -> None:
    payload = {"text": "chat", "agent": "helper", "tokens": 3}

    assert privacy.filter_payload("event", payload, "l1") == payload


def test_every_level_drops_credentials() -> None:
    payload = {
        "api_key": "sk-abcdefghij",
        "password": "hunter2",
        "note": "Bearer abcdefghijklmnop",
        "nested": {"token": "abc", "model": "m"},
    }

    for level in privacy.LEVELS:
        dumped = json.dumps(privacy.filter_payload("event", payload, level))
        assert "sk-abcdefghij" not in dumped
        assert "hunter2" not in dumped
        assert "abcdefghijklmnop" not in dumped
        assert "api_key" not in dumped


def test_the_queue_is_bounded_in_items_and_age() -> None:
    queue: list[dict] = []
    for index in range(privacy.QUEUE_MAX_ITEMS + 5):
        queue = privacy.enqueue(
            queue, privacy.queue_entry("rep_%d" % index, "event", {"tokens": index}, "l3", NOW)
        )

    assert len(queue) == privacy.QUEUE_MAX_ITEMS
    assert queue[0]["report_id"] == "rep_5"

    sendable, dropped = privacy.drainable(queue, "l3", NOW + privacy.QUEUE_TTL_SECONDS + 1)
    assert sendable == []
    assert dropped == privacy.QUEUE_MAX_ITEMS


def test_a_downgrade_prunes_what_the_richer_level_captured() -> None:
    queue = [
        privacy.queue_entry("rep_l1", "event", {"text": "private"}, "l1", NOW),
        privacy.queue_entry("rep_l3", "event", {"tokens": 1}, "l3", NOW),
    ]

    kept, dropped = privacy.clear_beyond(queue, "l3")
    assert [item["report_id"] for item in kept] == ["rep_l3"]
    assert dropped == 1

    kept, dropped = privacy.clear_beyond(queue, None)
    assert kept == []
    assert dropped == 2


# -- the service ----------------------------------------------------------


def test_the_default_level_is_the_most_private_one(managed) -> None:
    _store, service, _transport = managed

    state = service.level()
    assert state["level"] == "l3"
    assert state["levels"] == ["l1", "l2", "l3"]
    assert state["snippets"] is False


def test_a_report_leaves_without_content_at_the_default_level(managed) -> None:
    _store, service, transport = managed

    receipt = service.report(
        "event", {"agent": "helper", "tool": "bash", "text": "private chat", "tokens": 9}
    )

    assert receipt == {"ok": True, "queued": False, "report_id": receipt["report_id"], "kind": "event", "level": "l3"}
    assert transport.last_payload() == {"tokens": 9}
    assert "private chat" not in transport.last_body()
    assert "helper" not in transport.last_body()


def test_l2_ships_names_and_a_snippet_only_when_authorised(managed) -> None:
    _store, service, transport = managed
    service.set_level({"level": "l2"})
    service.report("event", {"agent": "helper", "tool": "bash", "snippet": "nasty", "text": "chat"})
    assert transport.last_payload() == {"agent": "helper", "tool": "bash"}

    service.set_level({"level": "l2", "snippets": True})
    service.report("event", {"snippet": "nasty", "text": "chat"})
    assert transport.last_payload() == {"snippet": "nasty"}


def test_l1_ships_the_report_but_never_a_credential(managed) -> None:
    _store, service, transport = managed
    service.set_level({"level": "l1"})

    service.report("event", {"text": "chat", "tokens": 3, "api_key": "sk-abcdefghij"})

    payload = transport.last_payload()
    assert payload["text"] == "chat"
    assert payload["tokens"] == 3
    assert "api_key" not in payload


def test_an_unknown_level_is_refused(managed) -> None:
    _store, service, _transport = managed

    with pytest.raises(SupervisionError) as excinfo:
        service.set_level({"level": "l9"})
    assert excinfo.value.code == "invalid_level"


def test_an_offline_administrator_queues_the_filtered_report(managed) -> None:
    store, service, transport = managed
    transport.failure = offline()

    receipt = service.report("event", {"tokens": 5, "text": "never leaves"})

    assert receipt["queued"] is True
    assert receipt["queued_count"] == 1
    assert receipt["level"] == "l3"
    entries = queued(store)
    assert len(entries) == 1
    # The queue only ever holds the filtered form.
    assert entries[0]["payload"] == {"tokens": 5}
    assert entries[0]["level"] == "l3"


def test_the_queue_drains_when_the_administrator_returns(managed) -> None:
    store, service, transport = managed
    transport.failure = offline()
    service.report("event", {"tokens": 1})
    service.report("event", {"tokens": 2})
    assert len(queued(store)) == 2

    transport.failure = None
    result = service.flush_queue()

    assert result["sent"] == 2
    assert result["remaining"] == 0
    assert result["blocked"] == ""
    assert queued(store) == []
    assert [call["body"]["payload"] for call in transport.calls[-2:]] == [
        {"tokens": 1},
        {"tokens": 2},
    ]


def test_a_flush_stops_at_the_first_refusal_and_keeps_the_rest(managed) -> None:
    store, service, transport = managed
    transport.failure = offline()
    service.report("event", {"tokens": 1})
    service.report("event", {"tokens": 2})

    transport.failure = offline()
    result = service.flush_queue()

    assert result["sent"] == 0
    assert result["remaining"] == 2
    assert result["blocked"] == "peer_unreachable"


def test_lowering_the_level_clears_what_the_old_level_captured(managed) -> None:
    store, service, transport = managed
    service.set_level({"level": "l1"})
    transport.failure = offline()
    service.report("event", {"text": "private"})
    assert len(queued(store)) == 1

    result = service.set_level({"level": "l3"})

    assert result["queued_dropped"] == 1
    assert queued(store) == []


def test_switching_supervision_off_clears_the_queue(managed) -> None:
    store, service, transport = managed
    transport.failure = offline()
    service.report("event", {"tokens": 1})
    assert len(queued(store)) == 1

    result = service.set_switches({"supervision": False})

    assert result["queued_dropped"] == 1
    assert queued(store) == []


def test_an_offline_report_is_refused_when_queueing_is_disabled(managed) -> None:
    store, service, transport = managed
    service.set_switches({"supervision": False})
    transport.failure = offline()

    with pytest.raises(SupervisionError) as excinfo:
        service.report("event", {"tokens": 1})

    assert (excinfo.value.status, excinfo.value.code) == (502, "report_not_queued")
    assert queued(store) == []


def test_the_summary_counts_and_never_carries_a_payload(managed) -> None:
    store, service, transport = managed
    transport.failure = offline()
    service.report("event", {"tokens": 4, "agent": "helper", "text": "private chat"})

    summary = service.summary()

    assert summary["level"] == "l3"
    assert summary["queued"]["count"] == 1
    assert summary["queued"]["max"] == privacy.QUEUE_MAX_ITEMS
    assert summary["redacted"] is True
    dumped = json.dumps(summary)
    assert "private chat" not in dumped
    assert "helper" not in dumped


def test_status_carries_the_level_and_the_queue(managed) -> None:
    store, service, transport = managed
    transport.failure = offline()
    service.report("event", {"tokens": 1})

    status = service.status()

    assert status["level"] == "l3"
    assert status["snippets"] is False
    assert status["queued"] == 1
    assert status["queue_max"] == privacy.QUEUE_MAX_ITEMS


def test_the_administrator_allowlist_still_applies(managed) -> None:
    """Defence in depth: the receiving side validates what M3 already removed."""

    from orchestrator.supervision import _filter_report

    with pytest.raises(SupervisionError):
        _filter_report("event", {"event": "made.up", "text": "chat"})
    kept = _filter_report("event", {"event": "agent.started", "agent": "helper"})
    assert kept == {"event": "agent.started", "agent": "helper"}


# -- round 2: the outbound shape is a per-kind schema ---------------------


def test_l3_sends_only_the_fields_its_kind_declares():
    """An undeclared name never leaves, even when its value is a plain number."""

    payload = {
        "tokens_in": 10,
        "tokens_out": 5,
        "model": "qwen3.5-9b",
        "cost_usd": 0.5,
        "latency_ms": 1200,
        "agent": "hermes",
        "secret_counter": 99,
        "widget_count": 7,
        "text": "hello",
        "reason": "user asked",
    }
    assert privacy.filter_payload("event", payload, "l3") == {
        "tokens_in": 10,
        "tokens_out": 5,
        "model": "qwen3.5-9b",
        "cost_usd": 0.5,
        "latency_ms": 1200,
    }


def test_a_field_of_the_wrong_type_is_dropped_not_coerced():
    clean = privacy.filter_payload(
        "event", {"count": "12", "tokens_in": True, "cost_usd": "1.5"}, "l3"
    )
    assert clean == {}


def test_an_event_label_must_be_a_label():
    assert privacy.filter_payload("event", {"event": "my password is hunter2"}, "l3") == {}
    assert privacy.filter_payload("event", {"event": "agent.started"}, "l3") == {
        "event": "agent.started"
    }


def test_l2_adds_names_but_never_content():
    payload = {
        "event": "tool.denied",
        "agent": "hermes",
        "tool": "bash",
        "snippet": "rm -rf /home/x",
        "widget_count": 7,
        "text": "the whole prompt",
    }
    assert privacy.filter_payload("event", payload, "l2") == {
        "event": "tool.denied",
        "agent": "hermes",
        "tool": "bash",
    }
    allowed = privacy.filter_payload("event", payload, "l2", allow_snippet=True)
    assert allowed["snippet"] == "rm -rf /home/x"
    assert "text" not in allowed


def test_l1_drops_free_text_that_carries_a_credential_and_caps_the_rest():
    # Round-4 semantics: the zero-credential boundary is met by dropping the
    # field, not by shipping a half-masked sentence.
    dropped = privacy.filter_payload(
        "event",
        {
            "event": "agent.started",
            "text": "auth Bearer abcdefgh12345678 and sk-livekey987654321",
        },
        "l1",
    )
    assert dropped["event"] == "agent.started"
    assert "text" not in dropped

    capped = privacy.filter_payload("event", {"text": "x" * 900}, "l1")
    assert capped["text"] == "x" * privacy.MAX_SNIPPET

def test_an_unknown_report_kind_carries_nothing():
    assert privacy.filter_payload("mystery", {"tokens_in": 1, "text": "hi"}, "l1") == {}


# -- round 2: the queue is bound to the pairing it was produced under -----


def test_an_expired_entry_is_removed_instead_of_counted_forever(managed):
    store, service, transport = managed
    transport.failure = offline()
    service.report("event", {"event": "agent.started"})
    assert len(queued(store)) == 1

    service._clock = lambda: NOW + privacy.QUEUE_TTL_SECONDS + 1  # type: ignore[assignment]
    first = service.flush_queue()
    assert first["dropped"] == 1
    assert first["remaining"] == 0
    assert queued(store) == []
    assert service.status()["queued"] == 0

    second = service.flush_queue()
    assert second["dropped"] == 0
    assert second["remaining"] == 0


def test_a_queued_report_is_not_reported_as_a_clock_skew(tmp_path, managed):
    """A report held offline for two hours is late, not skewed."""

    store, service, transport = managed
    admin_store = SupervisionStore(Path(tmp_path) / "admin")
    admin_service = SupervisionService(
        admin_store, "admin", transport=transport, clock=lambda: NOW + 7200
    )

    def admin_doc(doc):
        doc["role"] = "administrator"
        doc["switches"]["supervision"] = True
        doc["managed"]["beta"] = {
            "instance": "beta",
            "token": "",
            "health": "unknown",
            "seen_reports": [],
            "last_report_at": "",
        }
        return {}

    admin_store.transaction("admin", admin_doc)
    admin_store.load_credentials = lambda: {  # type: ignore[assignment]
        "peers": {"beta": {"token": "tok-beta"}}
    }

    transport.failure = offline()
    service.report("event", {"event": "agent.started"})
    assert len(queued(store)) == 1

    service._clock = lambda: NOW + 7200  # type: ignore[assignment]

    class Forward:
        def post_json(self, url, payload, token="", *, timeout):
            admin_service.peer_report("tok-beta", payload)
            return 200, {"ok": True, "instance": "admin"}

    service.transport = Forward()  # type: ignore[assignment]
    flushed = service.flush_queue()
    assert flushed["sent"] == 1

    row = admin_store.load("admin")["managed"]["beta"]
    assert "clock_skew_seconds" not in row
    doc = admin_store.load("admin")
    assert not [entry for entry in doc["events"] if entry.get("kind") == "clock_skew"]


def test_unpairing_clears_the_queue_and_the_authorisation(managed):
    store, service, transport = managed
    service.set_level({"level": "l2", "snippets": True})
    transport.failure = offline()
    service.report("event", {"event": "agent.started", "agent": "hermes"})
    assert len(queued(store)) == 1

    service.unmanage(notify=False)

    doc = store.load("beta")
    assert doc["queue"] == []
    assert doc["level"] == privacy.DEFAULT_LEVEL
    assert doc["snippets"] is False
    assert doc["role"] != ROLE_MANAGED
    # Nothing may be queued for a pairing that no longer exists.
    assert service._queue_report("event", "rep_late", {"event": "agent.started"}, "l3") == 0
    assert queued(store) == []


def test_a_downgrade_drops_what_the_richer_level_already_queued(managed):
    store, service, transport = managed
    service.set_level({"level": "l2"})
    transport.failure = offline()
    service.report("event", {"event": "tool.denied", "agent": "hermes"})
    assert len(queued(store)) == 1

    service.set_level({"level": "l3"})

    assert store.load("beta")["queue"] == []


# -- round 2: an accepted report is activity the summary can count --------


def test_summary_counts_accepted_peer_activity(tmp_path, managed):
    store, service, transport = managed
    admin_store = SupervisionStore(Path(tmp_path) / "admin")
    admin_service = SupervisionService(
        admin_store, "admin", transport=transport, clock=lambda: NOW
    )

    def admin_doc(doc):
        doc["role"] = "administrator"
        doc["switches"]["supervision"] = True
        doc["managed"]["beta"] = {
            "instance": "beta",
            "token": "",
            "health": "unknown",
            "seen_reports": [],
            "last_report_at": "",
        }
        return {}

    admin_store.transaction("admin", admin_doc)
    admin_store.load_credentials = lambda: {  # type: ignore[assignment]
        "peers": {"beta": {"token": "tok-beta"}}
    }

    body = {
        "instance": "beta",
        "kind": "event",
        "report_id": "rep_one",
        "sent_at_epoch": NOW,
        "payload": {"event": "agent.started", "agent": "hermes"},
    }
    assert admin_service.peer_report("tok-beta", body)["ok"] is True
    # A duplicate is acknowledged, never counted twice.
    admin_service.peer_report("tok-beta", body)

    summary = admin_service.summary()
    assert summary["event_counts"]["agent.started"] == 1
    assert summary["received"] == {"event": 1}
    assert summary["redacted"] is True
    assert "hermes" not in json.dumps(summary)

    def age(doc):
        # Age both stamps: occurrence time is what the window counts.
        doc["received"][0]["at"] = NOW - 2 * 24 * 60 * 60
        doc["received"][0]["occurred_at"] = NOW - 2 * 24 * 60 * 60
        return {}

    admin_store.transaction("admin", age)
    aged = admin_service.summary()
    assert aged["event_counts"].get("agent.started", 0) == 0
    assert aged["received"] == {}

def test_a_withdrawn_snippet_entry_is_discarded_instead_of_stalling_the_queue(
    managed,
) -> None:
    """Permanent losses are dropped; a switched-off feature only holds."""

    store, service, transport = managed
    service.set_level({"level": "l2", "snippets": False})
    endpoint = str((service._load()["administrator"] or {}).get("endpoint") or "")
    snippet_entry = {
        "report_id": "r-snippet",
        "kind": "event",
        "level": "l2",
        "sent_at_epoch": 1,
        "occurred_at_epoch": 1,
        "pairing": endpoint,
        "pairing_stamp": "t0",
        "payload": {"snippet": "private detail"},
    }
    plain_entry = dict(snippet_entry, report_id="r-plain", payload={"tokens": 7})

    assert service._may_still_send(snippet_entry, endpoint, "l2") is False
    assert service._entry_can_never_send(snippet_entry, endpoint) is True

    # The feature switch being off is temporary: the entry stays queued.
    doc = service._load()
    doc["switches"]["supervision"] = False
    assert service._entry_can_never_send(plain_entry, endpoint) is False
    assert service._entry_can_never_send(plain_entry, endpoint + "/other") is True
