"""One BGE fallback alert per process per caller shape, with a suppression tally.

The vector dependency warning used to fire once per 60-second window, which turned
one unavailable dependency into several thousand lines per day. These tests pin the
replacement behaviour: a single WARNING per shape for the life of the process, a
tally that only grows, and no change to the fallback encoder itself.
"""

from __future__ import annotations

import logging

import pytest

from orchestrator import bridge_memory


def _raise_missing_numpy(workspace: str = "noise-workspace") -> None:
    bridge_memory._report_encoder_unavailable(
        ModuleNotFoundError("PRIVATE-IMPORT-ERROR", name="numpy"), workspace
    )


def _alerts(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "hashi.bridge_memory"]


def _warnings(caplog) -> list[str]:
    return [msg for msg in _alerts(caplog) if msg.startswith("Semantic vector memory encoder")]


@pytest.fixture(autouse=True)
def _fresh_diagnostics(monkeypatch):
    monkeypatch.setattr(bridge_memory, "_BGE_DIAGNOSTIC_SUPPRESSED", {})
    # raising=False keeps the reverse check honest: without the fix these tests
    # must fail on behaviour (a repeat alert / a rolling-back tally), not on a
    # missing module attribute.
    monkeypatch.setattr(bridge_memory, "_BGE_DIAGNOSTIC_SUPPRESSED_TOTAL", 0, raising=False)


def test_same_alert_logs_once_per_process_and_counts_the_rest(caplog):
    with caplog.at_level(logging.WARNING, logger="hashi.bridge_memory"):
        for _ in range(40):
            _raise_missing_numpy()

    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert "suppressed=0" in warnings[0]
    assert "dependency=numpy" in warnings[0]
    assert bridge_memory.bge_fallback_suppressed_total() == 39


def test_distinct_workspaces_still_get_their_own_single_alert(caplog):
    with caplog.at_level(logging.WARNING, logger="hashi.bridge_memory"):
        for workspace in ("workspace-a", "workspace-b", "workspace-a"):
            _raise_missing_numpy(workspace)

    warnings = _warnings(caplog)
    assert len(warnings) == 2
    assert any("workspace=workspace-a" in msg for msg in warnings)
    assert any("workspace=workspace-b" in msg for msg in warnings)
    assert bridge_memory.bge_fallback_suppressed_total() == 1


def test_a_shape_reported_before_saturation_stays_quiet_after_it(caplog):
    """The cap must not forget a shape that already alerted."""

    cap = bridge_memory._BGE_DIAGNOSTIC_MAX_KEYS
    with caplog.at_level(logging.WARNING, logger="hashi.bridge_memory"):
        _raise_missing_numpy("first-workspace")
        for index in range(cap):
            _raise_missing_numpy(f"cap-workspace-{index}")
        tally_at_saturation = bridge_memory.bge_fallback_suppressed_total()
        caplog.clear()
        _raise_missing_numpy("first-workspace")

    assert _warnings(caplog) == []
    assert bridge_memory.bge_fallback_suppressed_total() == tally_at_saturation + 1
    assert len(bridge_memory._BGE_DIAGNOSTIC_SUPPRESSED) == cap + 1


def test_capacity_keeps_the_table_bounded_and_the_tally_monotonic(caplog):
    cap = bridge_memory._BGE_DIAGNOSTIC_MAX_KEYS
    workspaces = [f"cap-workspace-{index}" for index in range(cap + 1)]

    tallies: list[int] = []
    with caplog.at_level(logging.WARNING, logger="hashi.bridge_memory"):
        for _round in range(3):
            for workspace in workspaces:
                _raise_missing_numpy(workspace)
            tallies.append(bridge_memory.bge_fallback_suppressed_total())

    warnings = _warnings(caplog)
    occurrences = 3 * len(workspaces)
    # 128 tracked shapes plus a single overflow slot, each reported exactly once.
    assert len(warnings) == cap + 1
    assert len(bridge_memory._BGE_DIAGNOSTIC_SUPPRESSED) == cap + 1
    assert tallies == sorted(tallies), tallies
    # Nothing is suppressed in the first pass; every later hit is counted.
    assert tallies == [(cap + 1) * step for step in range(3)]
    assert tallies[-1] == occurrences - (cap + 1)


def test_fallback_encoder_behaviour_is_untouched(caplog):
    encoder = bridge_memory.LocalEmbeddingEncoder()

    with caplog.at_level(logging.WARNING, logger="hashi.bridge_memory"):
        first = encoder.encode("memory retrieval still works")
        for _ in range(5):
            _raise_missing_numpy()
        second = encoder.encode("memory retrieval still works")

    assert first == second
    assert encoder.ready is True
    assert encoder.error is None
    assert sum(first) > 0
# HASHI-Fingerprint: hfp_cd93f23749b44d1ab192126458c512f5
