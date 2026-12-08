"""Supervision M3 (round 9): queue round trip, epoch shape, model source, requeue slot.

The three behavioural cases are written against the module that owns the
decision.  The requeue slot is pinned at the call site because the decision is
one expression inside a transaction that needs a live store and transport.
"""

from __future__ import annotations

import io
import json
import pathlib

from orchestrator import supervision_privacy as privacy

ROOT = pathlib.Path(__file__).resolve().parents[1]
SOURCE = io.open(ROOT / "orchestrator" / "supervision.py", encoding="utf-8").read()

NOW = 1_760_000_000.0


def test_a_queued_entry_keeps_its_pairing_across_a_store_reload():
    entry = privacy.queue_entry(
        "rid-1",
        "heartbeat",
        {"event": "heartbeat", "count": 1},
        "L3",
        NOW,
    )
    entry["pairing"] = "http://127.0.0.1:1"
    entry["pairing_stamp"] = "2026-12-08T00:00:00+11:00"

    reloaded = privacy.normalise_queue(json.loads(json.dumps([entry])))

    assert len(reloaded) == 1
    assert reloaded[0]["pairing"] == "http://127.0.0.1:1"
    assert reloaded[0]["pairing_stamp"] == "2026-12-08T00:00:00+11:00"


def test_a_queued_entry_without_a_pairing_stamp_stays_stamp_less():
    reloaded = privacy.normalise_queue([{"report_id": "rid-2", "kind": "heartbeat"}])

    assert reloaded[0]["pairing"] == ""
    assert reloaded[0]["pairing_stamp"] == ""


def test_a_float_epoch_from_the_queue_is_still_a_real_timestamp():
    # The queue stores epochs as float, so a replay must not lose its stamp and
    # fall back to the arrival time on the peer.
    assert privacy.semantic_ok("occurred_at_epoch", float(int(NOW))) is True
    assert privacy.semantic_ok("reported_at_epoch", NOW + 0.5) is False
    assert privacy.semantic_ok("occurred_at_epoch", int(NOW)) is True


def test_the_service_fails_closed_when_the_model_catalogue_is_unknown():
    # The service passes the empty set when the catalogue cannot be read, so a
    # model name that merely looks plausible is omitted.
    assert privacy.semantic_ok("model", "qwen3", trusted_models=frozenset()) is False
    assert privacy.semantic_ok("model", "qwen3", trusted_models=frozenset({"qwen3"})) is True
    assert 'trusted_models=(_trusted_models() or frozenset())' in SOURCE


def test_a_claimed_entry_at_the_head_is_put_back_at_the_head():
    # \position or -1\ turned the head slot (0) into "append", so a failed post
    # moved the entry behind everything that was queued after it.
    assert 'int(claim.get("position") or -1)' not in SOURCE
    assert '(-1 if claim.get("position") is None else int(claim.get("position")))' in SOURCE


def test_the_pairing_stamp_is_compared_even_when_the_entry_carries_none():
    assert 'if stamp != str(administrator.get("paired_at") or ""):' in SOURCE
