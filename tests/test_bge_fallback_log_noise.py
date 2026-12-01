"""One BGE fallback alert per process per caller shape, with a suppression tally.

The vector dependency warning used to fire once per 60-second window, which turned
one unavailable dependency into several thousand lines per day. These tests pin the
replacement behaviour: a single WARNING, a counter for everything collapsed, and no
change to the fallback encoder itself.
"""

from __future__ import annotations

import logging

from orchestrator import bridge_memory


def _raise_missing_numpy(workspace: str = "noise-workspace") -> None:
    bridge_memory._report_encoder_unavailable(
        ModuleNotFoundError("PRIVATE-IMPORT-ERROR", name="numpy"), workspace
    )


def _alerts(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "hashi.bridge_memory"]


def test_same_alert_logs_once_per_process_and_counts_the_rest(monkeypatch, caplog):
    monkeypatch.setattr(bridge_memory, "_BGE_DIAGNOSTIC_SUPPRESSED", {})

    with caplog.at_level(logging.WARNING, logger="hashi.bridge_memory"):
        for _ in range(40):
            _raise_missing_numpy()

    warnings = [msg for msg in _alerts(caplog) if msg.startswith("Semantic vector memory encoder")]
    assert len(warnings) == 1
    assert "suppressed=0" in warnings[0]
    assert "dependency=numpy" in warnings[0]
    assert bridge_memory.bge_fallback_suppressed_total() == 39


def test_distinct_workspaces_still_get_their_own_single_alert(monkeypatch, caplog):
    monkeypatch.setattr(bridge_memory, "_BGE_DIAGNOSTIC_SUPPRESSED", {})

    with caplog.at_level(logging.WARNING, logger="hashi.bridge_memory"):
        for workspace in ("workspace-a", "workspace-b", "workspace-a"):
            _raise_missing_numpy(workspace)

    warnings = [msg for msg in _alerts(caplog) if msg.startswith("Semantic vector memory encoder")]
    assert len(warnings) == 2
    assert any("workspace=workspace-a" in msg for msg in warnings)
    assert any("workspace=workspace-b" in msg for msg in warnings)
    assert bridge_memory.bge_fallback_suppressed_total() == 1


def test_key_cap_evicts_without_losing_the_new_alert(monkeypatch, caplog):
    saturated = {(f"workspace-{index}", (), "ModuleNotFoundError", "numpy"): index for index in range(128)}
    monkeypatch.setattr(bridge_memory, "_BGE_DIAGNOSTIC_SUPPRESSED", saturated)

    with caplog.at_level(logging.WARNING, logger="hashi.bridge_memory"):
        _raise_missing_numpy()

    warnings = [msg for msg in _alerts(caplog) if msg.startswith("Semantic vector memory encoder")]
    assert len(warnings) == 1
    assert len(bridge_memory._BGE_DIAGNOSTIC_SUPPRESSED) == 128


def test_fallback_encoder_behaviour_is_untouched(monkeypatch, caplog):
    monkeypatch.setattr(bridge_memory, "_BGE_DIAGNOSTIC_SUPPRESSED", {})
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
