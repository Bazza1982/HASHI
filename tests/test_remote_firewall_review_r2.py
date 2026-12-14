"""Regressions for the R2 review: lifespan ownership, strict disable, CLI
argument shape, unreadable policy and repair receipts.

Each test drives the real functions; no firewall, PowerShell or network is
touched (the runner and the subprocess are replaced where needed).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from remote.api import firewall_policy as fp
from remote.api import server as remote_server


# ── P1 1: the maintenance loop belongs to the real lifespan ──────────────────


def test_the_lifespan_starts_and_stops_the_maintenance_loop(tmp_path, monkeypatch):
    started: list = []

    async def loop(**kwargs):
        started.append(kwargs)
        try:
            await asyncio.Event().wait()
        finally:
            started.append("cancelled")

    monkeypatch.setattr(remote_server, "firewall_maintenance_loop", loop)
    monkeypatch.setattr(remote_server, "_recover_restart_notifications", lambda: 300.0)
    monkeypatch.setattr(remote_server, "_hashi_root", str(tmp_path))
    monkeypatch.setattr(remote_server, "_control_code_root", str(tmp_path))

    async def scenario():
        lifespan = remote_server._restart_notification_lifespan(object())
        await lifespan.__aenter__()  # application startup
        task = remote_server._FIREWALL_TASK.get("task")
        assert task is not None, "the lifespan must own the maintenance task"
        await asyncio.sleep(0)
        await lifespan.__aexit__(None, None, None)  # application shutdown
        return task

    task = asyncio.run(scenario())
    assert started and started[0]["root"] == tmp_path
    assert "cancelled" in started
    assert task.cancelled() or task.done()
    assert remote_server._FIREWALL_TASK.get("task") is None


def test_the_app_does_not_rely_on_router_startup_handlers():
    source = Path(remote_server.__file__).read_text(encoding="utf-8")
    assert 'add_event_handler("startup"' not in source
    assert 'add_event_handler("shutdown"' not in source


# ── P1 2a: peer dictionaries become usable addresses ─────────────────────────


def test_peer_address_candidates_in_production_shape_are_understood():
    assert remote_server.firewall_address_texts(
        [{"host": "10.0.0.5", "port": 8766}, {"address": "10.0.0.6"}]
    ) == ["10.0.0.5", "10.0.0.6"]
    assert remote_server.firewall_address_texts(
        {"candidates": ["10.0.0.7", {"ip": "10.0.0.8"}]}
    ) == ["10.0.0.7", "10.0.0.8"]
    assert remote_server.firewall_address_texts({"address_candidates": ["10.0.0.9"]}) == [
        "10.0.0.9"
    ]
    assert remote_server.firewall_address_texts([{"port": 8766}]) == []
    assert fp.usable_addresses(
        remote_server.firewall_address_texts([{"host": "10.0.0.5"}])
    ) == ["10.0.0.5"]


# ── P1 2b: strict without a peer disables instead of skipping ───────────────


def test_a_strict_scope_without_a_peer_reaches_the_worker_as_an_empty_list(tmp_path, monkeypatch):
    fp.save_policy(tmp_path, "strict_paired")
    monkeypatch.setattr(remote_server, "firewall_paired_addresses", lambda: [])
    monkeypatch.setattr(remote_server, "firewall_local_addresses", lambda: ["10.0.0.5"])
    calls: list = []

    def runner(**kwargs):
        calls.append(kwargs)
        return {"ok": True, "exit_code": 0}

    plan = remote_server.plan_firewall_maintenance(
        root=tmp_path, port=8766, local_addresses=["10.0.0.5"], paired_addresses=[]
    )
    assert plan["action"] == "apply"
    assert plan["scope"]["remote_address"] == []

    outcome = asyncio.run(
        remote_server.maintain_firewall_once(
            root=tmp_path,
            port=8766,
            code_root=tmp_path,
            hashi_root=tmp_path,
            runner=runner,
        )
    )
    assert outcome["result"] == "ok"
    assert [call["scope"]["remote_address"] for call in calls] == [[]]


# ── P1 2c: one structured argument carries the whole address list ───────────


def _capture_repair(monkeypatch, stdout: str, returncode: int = 0):
    import subprocess

    captured: list = []

    class Completed:
        def __init__(self):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = ""

    def fake_run(command, **_kwargs):
        captured.append(command)
        return Completed()

    monkeypatch.setattr(subprocess, "run", fake_run)
    return captured


def test_the_repair_passes_the_whole_address_list_once(tmp_path, monkeypatch):
    script = tmp_path / "bin" / "hashi_remote_ctl.ps1"
    script.parent.mkdir(parents=True)
    script.write_text("# placeholder", encoding="utf-8")
    captured = _capture_repair(monkeypatch, '{"repaired": true}')

    outcome = remote_server.run_firewall_repair(
        control_code_root=tmp_path,
        hashi_root=tmp_path,
        policy="strict_paired",
        scope={"remote_address": ["10.0.0.5", "10.0.0.6"]},
    )

    assert outcome["ok"] is True
    command = captured[0]
    assert command.count("-PairedAddress") == 1
    assert command[command.index("-PairedAddress") + 1] == "10.0.0.5,10.0.0.6"


def test_an_empty_strict_scope_asks_the_worker_to_disable(tmp_path, monkeypatch):
    script = tmp_path / "bin" / "hashi_remote_ctl.ps1"
    script.parent.mkdir(parents=True)
    script.write_text("# placeholder", encoding="utf-8")
    captured = _capture_repair(monkeypatch, '{"repaired": true}')

    outcome = remote_server.run_firewall_repair(
        control_code_root=tmp_path,
        hashi_root=tmp_path,
        policy="strict_paired",
        scope={"remote_address": []},
    )

    assert outcome["ok"] is True
    assert "-PairedAddress" not in captured[0]


def test_the_worker_script_keeps_a_disable_branch_for_an_empty_peer_list():
    script = Path(remote_server.__file__).resolve().parents[2] / "bin" / "hashi_remote_ctl.ps1"
    text = script.read_text(encoding="utf-8-sig")
    assert "tcp_rule_disabled_no_paired_peer" in text
    assert 'Assert-RemoteScopedProfiles -Profiles @("Domain", "Private")' in text


# ── P1 2d: a configured but unreadable policy must not widen ────────────────


def test_an_unreadable_policy_is_reported_and_never_widened(tmp_path, monkeypatch):
    path = tmp_path / "remote" / fp.POLICY_FILE
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    assert fp.policy_problem(tmp_path) == "policy_unreadable"

    monkeypatch.setattr(remote_server, "firewall_paired_addresses", lambda: [])
    plan = remote_server.plan_firewall_maintenance(root=tmp_path, port=8766)
    assert (plan["action"], plan["reason"]) == ("skip", "policy_unreadable")

    calls: list = []
    outcome = asyncio.run(
        remote_server.maintain_firewall_once(
            root=tmp_path,
            port=8766,
            code_root=tmp_path,
            hashi_root=tmp_path,
            runner=lambda **kwargs: calls.append(kwargs) or {"ok": True},
        )
    )
    assert outcome["action"] == "skip"
    assert calls == []


def test_a_policy_with_an_unknown_value_is_not_treated_as_readable(tmp_path):
    path = tmp_path / "remote" / fp.POLICY_FILE
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"policy": "wide_open"}), encoding="utf-8")
    assert fp.policy_problem(tmp_path) == "policy_invalid"


def test_a_bom_prefixed_policy_file_is_readable(tmp_path):
    path = tmp_path / "remote" / fp.POLICY_FILE
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps({"policy": "strict_paired"}).encode("utf-8"))
    assert fp.policy_problem(tmp_path) == ""
    assert fp.load_policy(tmp_path) == "strict_paired"


# ── P1 4: only a real success receipt may advance applied_at ────────────────


@pytest.mark.parametrize(
    ("stdout", "returncode", "error"),
    [
        ("", 0, "repair_receipt_missing"),
        ("not json", 0, "repair_receipt_missing"),
        ('{"repaired": false}', 0, "repair_not_confirmed"),
        ('{"changes": []}', 0, "repair_not_confirmed"),
        ('{"repaired": true}', 1, "repair_not_confirmed"),
    ],
)
def test_a_missing_or_negative_receipt_never_counts_as_success(
    tmp_path, monkeypatch, stdout, returncode, error
):
    script = tmp_path / "bin" / "hashi_remote_ctl.ps1"
    script.parent.mkdir(parents=True)
    script.write_text("# placeholder", encoding="utf-8")
    _capture_repair(monkeypatch, stdout, returncode)

    outcome = remote_server.run_firewall_repair(
        control_code_root=tmp_path,
        hashi_root=tmp_path,
        policy="trusted_lan",
        scope={"remote_address": "LocalSubnet"},
    )

    assert outcome["ok"] is False
    assert outcome["error"] == error


def test_a_failed_receipt_keeps_the_tick_retryable(tmp_path, monkeypatch):
    fp.save_policy(tmp_path, "trusted_lan")
    monkeypatch.setattr(remote_server, "firewall_paired_addresses", lambda: [])
    monkeypatch.setattr(remote_server, "firewall_local_addresses", lambda: ["10.0.0.5"])

    outcome = asyncio.run(
        remote_server.maintain_firewall_once(
            root=tmp_path,
            port=8766,
            code_root=tmp_path,
            hashi_root=tmp_path,
            runner=lambda **kwargs: {"ok": False, "error": "repair_receipt_missing"},
        )
    )

    assert outcome["result"] == "failed"
    state = fp.load_state(tmp_path)
    assert state["result"] == "failed"
    assert float(state["applied_at"]) == 0.0
