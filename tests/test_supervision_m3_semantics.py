"""Supervision M3 round 4: metadata semantics and occurrence-time summaries.

Two review gaps are locked here:

* a field whose name promises a timestamp, a digest, a model name or a label has
  to carry exactly that shape -- a type tag plus a length cap is not metadata;
* the administrator summary aggregates received reports by the time they
  *happened*, over a caller-chosen window (daily default, weekly on request).

Plus: a queued snippet needs the administrator's authorisation at send time.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from orchestrator import supervision_privacy as privacy
from orchestrator.supervision import (
    ROLE_MANAGED,
    SupervisionService,
    SupervisionStore,
)

NOW = 1_000_000.0


class Recorder:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def post_json(self, url, payload, headers=None, timeout=None):  # noqa: ANN001
        self.calls.append({"url": url, "body": payload})
        return 202, {"ok": True}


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


def _kind_with(field: str) -> str:
    for kind, schema in privacy.REPORT_SCHEMAS.items():
        if field in schema:
            return kind
    raise AssertionError(f"no report kind declares {field!r}")


# -- metadata carries its declared shape --------------------------------


def test_a_digest_field_must_actually_be_a_digest() -> None:
    kind = _kind_with("state_digest")
    junk = privacy.filter_payload(kind, {"state_digest": "not-a-digest"}, privacy.LEVEL_L3)
    assert "state_digest" not in junk

    real = "0123456789abcdef" * 4
    kept = privacy.filter_payload(kind, {"state_digest": real}, privacy.LEVEL_L3)
    assert kept["state_digest"] == real


def test_a_timestamp_field_must_be_a_plausible_epoch() -> None:
    assert privacy.semantic_ok("occurred_at_epoch", "2026-12-08T00:00:00Z") is False
    assert privacy.semantic_ok("occurred_at_epoch", 42) is False
    assert privacy.semantic_ok("occurred_at_epoch", True) is False
    assert privacy.semantic_ok("occurred_at_epoch", 1_800_000_000) is True
    assert privacy.semantic_ok("sent_at_epoch", 1_800_000_000) is True


def test_a_model_field_must_not_smuggle_a_credential() -> None:
    kind = _kind_with("model")
    leaked = privacy.filter_payload(kind, {"model": "sk-abcdefgh1234"}, privacy.LEVEL_L3)
    assert "model" not in leaked

    kept = privacy.filter_payload(kind, {"model": "qwen3.5-9b:bf16"}, privacy.LEVEL_L3)
    assert kept["model"] == "qwen3.5-9b:bf16"


def test_a_label_field_must_be_a_label() -> None:
    assert privacy.semantic_ok("event", "policy.denied") is True
    assert privacy.semantic_ok("event", "the user asked me to") is False
    assert privacy.semantic_ok("status", "ok\nsecond line") is False


def test_a_count_field_must_be_numeric() -> None:
    assert privacy.semantic_ok("count", 12) is True
    assert privacy.semantic_ok("count", "twelve") is False
    assert privacy.semantic_ok("tokens_out", 12) is True


def test_unknown_names_fall_through_the_semantic_layer() -> None:
    # The per-kind schema already decided these may travel; the semantic layer
    # must not invent extra rules for names it does not know.
    assert privacy.semantic_ok("agent", "helper") is True
    assert privacy.semantic_ok("whatever", "anything") is True


# -- L1 free text has one projection rule --------------------------------


def test_l1_free_text_goes_through_the_content_projection() -> None:
    assert privacy.project_content("call me back with Bearer abcdefgh12345678") is None
    assert privacy.project_content("   ") is None
    assert privacy.project_content("[redacted]") is None
    assert privacy.project_content(12) is None
    assert privacy.project_content("please review yesterday's report") == (
        "please review yesterday's report"
    )


def test_l1_drops_a_content_field_that_still_carries_a_credential() -> None:
    kind = next(iter(privacy.REPORT_SCHEMAS))
    out = privacy.filter_payload(
        kind, {"text": "token sk-abcdefgh12345678 please"}, privacy.LEVEL_L1
    )
    assert "text" not in out

    clean = privacy.filter_payload(kind, {"text": "please review the report"}, privacy.LEVEL_L1)
    assert clean["text"] == "please review the report"


# -- summary aggregates by occurrence ------------------------------------


def test_received_reports_are_counted_by_occurrence_not_arrival(managed) -> None:
    store, service, _ = managed

    def seed(doc):
        doc["received"] = [
            {"at": NOW, "occurred_at": int(NOW - 2 * 3600), "kind": "activity", "label": "a"},
            {"at": NOW, "occurred_at": int(NOW - 30 * 3600), "kind": "activity", "label": "a"},
        ]
        return {}

    store.transaction("beta", seed)

    daily = service.summary()
    assert daily["received"].get("activity") == 1
    assert daily["received_window_seconds"] == 24 * 3600
    assert daily["received_coverage"]["counted"] == 1

    weekly = service.summary(window=7 * 24 * 3600)
    assert weekly["received"].get("activity") == 2
    assert weekly["received_window_seconds"] == 7 * 24 * 3600
    assert weekly["received_coverage"]["counted"] == 2


def test_a_report_without_an_occurrence_stamp_falls_back_to_arrival(managed) -> None:
    store, service, _ = managed

    def seed(doc):
        doc["received"] = [{"at": NOW, "kind": "heartbeat", "label": "hb"}]
        return {}

    store.transaction("beta", seed)
    assert service.summary()["received"].get("heartbeat") == 1


# -- a queued snippet needs the authorisation at send time ---------------


def _queued_snippet() -> dict:
    return {
        "report_id": "r1",
        "kind": "violation",
        "level": privacy.LEVEL_L2,
        "occurred_at_epoch": NOW,
        "sent_at_epoch": NOW,
        "attempts": 0,
        "pairing": "http://127.0.0.1:9",
        "pairing_stamp": "t0",
        "snippet_generation": 0,
        "payload": {"snippet": "the private words"},
    }


def test_a_queued_snippet_is_refused_once_the_authorisation_is_withdrawn(managed) -> None:
    store, service, _ = managed
    endpoint = "http://127.0.0.1:9"

    def authorise(doc):
        doc["level"] = privacy.LEVEL_L2
        doc["snippets"] = True
        return {}

    store.transaction("beta", authorise)
    assert service._may_still_send(_queued_snippet(), endpoint, privacy.LEVEL_L2) is True

    service.set_level({"level": "l2", "snippets": False})
    assert service._may_still_send(_queued_snippet(), endpoint, privacy.LEVEL_L2) is False

    service.set_level({"level": "l2", "snippets": True})
    assert service._entry_can_never_send(_queued_snippet(), endpoint) is True
    untracked = _queued_snippet()
    untracked.pop("snippet_generation")
    assert service._entry_can_never_send(untracked, endpoint) is True
