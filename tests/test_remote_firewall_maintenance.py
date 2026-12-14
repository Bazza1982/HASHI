"""Server-side wiring for firewall auto-maintenance.

The ticks are driven directly so no real firewall, PowerShell or network is
touched: ``runner`` is injected and every decision is read back from the state
file the production loop writes.
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

import pytest

from remote.api import firewall_policy as fp
from remote.api import server as remote_server


def _ok_runner(calls):
    def run(**kwargs):
        calls.append(kwargs)
        return {"ok": True, "exit_code": 0}

    return run


def _failing_runner(calls):
    def run(**kwargs):
        calls.append(kwargs)
        return {"ok": False, "error": "repair_unavailable"}

    return run


def _patch_environment(monkeypatch, *, local=("192.168.0.5",), paired=()):
    monkeypatch.setattr(remote_server, "firewall_local_addresses", lambda: list(local))
    monkeypatch.setattr(remote_server, "firewall_paired_addresses", lambda: list(paired))


def _tick(root: Path, *, runner, port=8766, now=None):
    return asyncio.run(
        remote_server.maintain_firewall_once(
            root=root,
            port=port,
            code_root=root,
            hashi_root=str(root),
            runner=runner,
            now=now,
        )
    )


def test_an_unconfigured_instance_never_touches_the_host(tmp_path):
    plan = remote_server.plan_firewall_maintenance(root=tmp_path, port=8766)
    assert (plan["action"], plan["reason"]) == ("skip", "policy_unset")


def test_a_configured_policy_plans_the_first_repair(tmp_path):
    fp.save_policy(tmp_path, "trusted_lan")
    plan = remote_server.plan_firewall_maintenance(
        root=tmp_path, port=8766, local_addresses=["192.168.0.5"]
    )
    assert plan["action"] == "apply"
    assert plan["scope"]["remote_address"] == "LocalSubnet"


def test_manual_policy_plans_nothing_even_when_configured(tmp_path):
    fp.save_policy(tmp_path, "manual")
    plan = remote_server.plan_firewall_maintenance(root=tmp_path, port=8766)
    assert (plan["action"], plan["reason"]) == ("skip", "policy_manual")


def test_a_tick_applies_once_then_leaves_the_host_alone(tmp_path, monkeypatch):
    fp.save_policy(tmp_path, "trusted_lan")
    _patch_environment(monkeypatch)
    calls: list = []

    first = _tick(tmp_path, runner=_ok_runner(calls))
    assert (first["action"], first["result"]) == ("apply", "ok")
    assert len(calls) == 1
    assert calls[0]["policy"] == "trusted_lan"
    assert calls[0]["scope"]["remote_address"] == "LocalSubnet"

    state = fp.load_state(tmp_path)
    assert state["result"] == "ok"
    assert state["fingerprint"] == first["fingerprint"]

    second = _tick(tmp_path, runner=_ok_runner(calls), now=state["applied_at"] + 5.0)
    assert (second["action"], second["reason"]) == ("skip", "unchanged")
    assert len(calls) == 1, "an unchanged host must not be rewritten"


def test_a_port_change_rewrites_the_rules(tmp_path, monkeypatch):
    fp.save_policy(tmp_path, "trusted_lan")
    _patch_environment(monkeypatch)
    calls: list = []
    _tick(tmp_path, runner=_ok_runner(calls))
    applied_at = fp.load_state(tmp_path)["applied_at"]

    changed = _tick(tmp_path, runner=_ok_runner(calls), port=8799, now=applied_at + 120.0)
    assert (changed["action"], changed["reason"]) == ("apply", "scope_changed")
    assert changed["scope"]["port"] == 8799
    assert len(calls) == 2


def test_an_ip_or_network_change_rewrites_the_rules(tmp_path, monkeypatch):
    fp.save_policy(tmp_path, "trusted_lan")
    _patch_environment(monkeypatch, local=["192.168.0.5"])
    calls: list = []
    _tick(tmp_path, runner=_ok_runner(calls))
    applied_at = fp.load_state(tmp_path)["applied_at"]

    _patch_environment(monkeypatch, local=["10.20.0.5"])
    moved = _tick(tmp_path, runner=_ok_runner(calls), now=applied_at + 120.0)
    assert (moved["action"], moved["reason"]) == ("apply", "scope_changed")
    assert len(calls) == 2


def test_a_failed_repair_is_recorded_then_retried(tmp_path, monkeypatch):
    fp.save_policy(tmp_path, "trusted_lan")
    _patch_environment(monkeypatch)
    failures: list = []

    first = _tick(tmp_path, runner=_failing_runner(failures), now=1000.0)
    assert first["result"] == "failed"
    state = fp.load_state(tmp_path)
    assert state["result"] == "failed"
    assert state["error"] == "repair_unavailable"

    cooling = _tick(tmp_path, runner=_failing_runner(failures), now=1010.0)
    assert cooling["reason"] == "cooldown"
    assert len(failures) == 1

    retries: list = []
    retried = _tick(tmp_path, runner=_ok_runner(retries), now=1200.0)
    assert (retried["action"], retried["reason"], retried["result"]) == (
        "apply",
        "retry_after_failure",
        "ok",
    )
    assert len(retries) == 1


def test_strict_paired_passes_the_paired_addresses_to_the_repair(tmp_path, monkeypatch):
    fp.save_policy(tmp_path, "strict_paired")
    _patch_environment(monkeypatch, paired=["192.168.0.9"])
    calls: list = []

    outcome = _tick(tmp_path, runner=_ok_runner(calls))
    assert outcome["scope"]["remote_address"] == ["192.168.0.9"]
    assert calls[0]["scope"]["remote_address"] == ["192.168.0.9"]


def test_strict_paired_without_a_peer_never_falls_back_to_the_subnet(tmp_path, monkeypatch):
    fp.save_policy(tmp_path, "strict_paired")
    _patch_environment(monkeypatch, local=[], paired=[])
    calls: list = []

    outcome = _tick(tmp_path, runner=_ok_runner(calls))
    # A strict scope with no peer must reach the worker so it can disable the
    # rules; skipping would leave whatever broad rule existed before.
    assert outcome["action"] == "apply"
    assert outcome.get("scope", {}).get("remote_address") == []
    assert len(calls) == 1 and calls[0]["scope"]["remote_address"] == []


def test_a_repair_that_raises_is_reported_not_propagated(tmp_path, monkeypatch):
    fp.save_policy(tmp_path, "trusted_lan")
    _patch_environment(monkeypatch)

    def boom(**_kwargs):
        raise RuntimeError("powershell exploded")

    outcome = _tick(tmp_path, runner=boom)
    assert outcome["result"] == "failed"
    assert "RuntimeError" in outcome["outcome"]["error"]
    assert fp.load_state(tmp_path)["result"] == "failed"


def test_a_missing_ctl_script_reports_repair_unavailable(tmp_path):
    result = remote_server.run_firewall_repair(
        control_code_root=tmp_path / "empty",
        hashi_root=str(tmp_path),
        policy="trusted_lan",
        scope={"remote_address": "LocalSubnet"},
    )
    assert result == {"ok": False, "error": "repair_unavailable"}


def test_the_loop_stops_cleanly_when_cancelled(tmp_path):
    async def scenario():
        task = asyncio.create_task(
            remote_server.firewall_maintenance_loop(
                root=tmp_path,
                port_getter=lambda: None,
                code_root=tmp_path,
                hashi_root=str(tmp_path),
                interval=5.0,
            )
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return task.cancelled()

    assert asyncio.run(scenario()) is True


def test_the_loop_tolerates_an_exploding_tick(tmp_path, monkeypatch):
    def explode(**_kwargs):
        raise RuntimeError("state directory vanished")

    monkeypatch.setattr(remote_server, "maintain_firewall_once", explode)

    async def scenario():
        task = asyncio.create_task(
            remote_server.firewall_maintenance_loop(
                root=tmp_path,
                port_getter=lambda: 8766,
                code_root=tmp_path,
                hashi_root=str(tmp_path),
                interval=5.0,
            )
        )
        await asyncio.sleep(0.05)
        alive = not task.done()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return alive

    assert asyncio.run(scenario()) is True, "one bad tick must not end the loop"
