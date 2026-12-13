"""Gate waits and progress counts must read the live boot state."""

from pathlib import Path

from orchestrator import banner as bn
from orchestrator import startup_manager as sm


def test_counts_follow_the_live_boot_state():
    boot = {"assistant": "pending", "support": "pending"}
    names = ("assistant",)
    assert sm._gating_counts(boot, names) == (0, 0)
    boot["assistant"] = "online"
    assert sm._gating_counts(boot, names) == (1, 0)
    boot["assistant"] = "failed"
    assert sm._gating_counts(boot, names) == (0, 1)


def test_counts_ignore_agents_outside_the_gate():
    boot = {"assistant": "online", "support": "pending"}
    assert sm._gating_counts(boot, ("assistant",)) == (1, 0)
    assert sm._gating_counts(boot, ("assistant", "support")) == (1, 0)
    boot["support"] = "online"
    assert sm._gating_counts(boot, ("assistant", "support")) == (2, 0)


def test_progress_counts_through_the_live_helper():
    source = Path(sm.__file__).read_text(encoding="utf-8")
    assert "ready_agents, failed_agents = _gating_counts(" in source
    assert "_gating_states" not in source


def test_the_wait_releases_when_the_gating_agent_settles_after_it_began():
    boot = {"assistant": "pending", "support": "pending"}
    ticks = {"n": 0}

    def sleep(_delay):
        ticks["n"] += 1
        if ticks["n"] == 3:
            boot["assistant"] = "online"

    bn.wait_for_gate_states(boot, frozenset({"assistant"}), sleep=sleep)
    assert ticks["n"] == 3


def test_a_deferred_agent_never_gates_the_wait():
    boot = {"assistant": "pending", "support": "pending"}
    ticks = {"n": 0}

    def sleep(_delay):
        ticks["n"] += 1
        boot["assistant"] = "online"
        if ticks["n"] > 50:
            raise AssertionError("the wait never released while support was pending")

    bn.wait_for_gate_states(boot, frozenset({"assistant"}), sleep=sleep)
    assert ticks["n"] == 1


def test_the_gate_asks_for_states_by_name():
    source = Path(bn.__file__).read_text(encoding="utf-8")
    assert "for name in gate_agents if name in boot_state" in source


def test_a_failed_gating_agent_counts_as_completed():
    """The non-managed repro: assistant fails, support comes online."""
    boot = {"assistant": "failed", "support": "online"}
    names = ("assistant", "support")
    ready, failed = sm._gating_counts(boot, names)
    assert (ready, failed) == (1, 1)
    assert ready + failed == len(names)
