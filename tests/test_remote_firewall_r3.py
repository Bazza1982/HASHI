"""Regressions for the R3 review of the firewall maintenance work.

Three defects are pinned here:

* a configured policy file that names no mode was read as ``trusted_lan``;
* the doctor receipt nests its verdict under ``repair`` while the Remote read
  ``repaired`` at the top level, so every real success looked unconfirmed;
* the planned port never reached the rule writer and no rule for an earlier
  port was retired, so a moved listener left an old allowance behind.

The PowerShell side is pinned by source shape because it cannot run here; the
Python side drives the real functions with a fake subprocess only.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from remote.api import firewall_policy as fp
from remote.api import server as remote_server


# ── P1 3: an incomplete configured policy must not widen rules ───────────────


def _write_policy(root: Path, payload: dict) -> None:
    path = Path(root) / "remote" / fp.POLICY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_a_policy_file_without_a_mode_is_not_read_as_the_default(tmp_path):
    _write_policy(tmp_path, {"schema_version": fp.STATE_SCHEMA_VERSION})

    assert fp.is_configured(tmp_path) is True
    assert fp.policy_problem(tmp_path) == "policy_invalid"


def test_an_unknown_mode_and_a_non_string_mode_are_invalid(tmp_path):
    _write_policy(tmp_path, {"policy": "any"})
    assert fp.policy_problem(tmp_path) == "policy_invalid"

    _write_policy(tmp_path, {"policy": {"name": "trusted_lan"}})
    assert fp.policy_problem(tmp_path) == "policy_invalid"


def test_an_absent_file_is_still_unset_rather_than_invalid(tmp_path):
    assert fp.is_configured(tmp_path) is False
    assert fp.policy_problem(tmp_path) == ""


def test_an_incomplete_policy_skips_the_tick_and_never_calls_the_runner(tmp_path, monkeypatch):
    _write_policy(tmp_path, {"schema_version": fp.STATE_SCHEMA_VERSION})
    calls: list = []

    async def runner(**kwargs):
        calls.append(kwargs)
        return {"ok": True}

    outcome = asyncio.run(
        remote_server.maintain_firewall_once(
            root=tmp_path,
            port=8766,
            code_root=tmp_path,
            hashi_root=tmp_path,
            runner=runner,
        )
    )

    assert outcome["action"] == "skip"
    assert outcome["reason"] == "policy_invalid"
    assert calls == []


# ── P1 1: the real doctor receipt nests the verdict under "repair" ───────────


def _capture(monkeypatch, stdout: str, returncode: int = 0):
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


def _script_dir(tmp_path: Path) -> Path:
    script = Path(tmp_path) / "bin" / "hashi_remote_ctl.ps1"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("# placeholder", encoding="utf-8")
    return tmp_path


def test_the_nested_doctor_receipt_counts_as_success(tmp_path, monkeypatch):
    if __import__("os").name != "nt":
        pytest.skip("run_firewall_repair shells out to powershell.exe")
    root = _script_dir(tmp_path)
    _capture(
        monkeypatch,
        json.dumps({"repair": {"repaired": True, "changes": ["tcp_rule_created"]}}),
    )

    outcome = remote_server.run_firewall_repair(
        control_code_root=root,
        hashi_root=root,
        policy="trusted_lan",
        scope={"remote_address": []},
        port=8766,
    )

    assert outcome["ok"] is True
    assert "error" not in outcome


@pytest.mark.parametrize(
    "stdout",
    [
        json.dumps({"repair": {"repaired": False}}),
        json.dumps({"repair": {"changes": []}}),
        json.dumps({"repair": "repaired"}),
    ],
)
def test_a_nested_receipt_still_rejects_a_missing_or_negative_verdict(
    tmp_path, monkeypatch, stdout
):
    if __import__("os").name != "nt":
        pytest.skip("run_firewall_repair shells out to powershell.exe")
    root = _script_dir(tmp_path)
    _capture(monkeypatch, stdout)

    outcome = remote_server.run_firewall_repair(
        control_code_root=root,
        hashi_root=root,
        policy="trusted_lan",
        scope={"remote_address": []},
        port=8766,
    )

    assert outcome["ok"] is False
    assert outcome["error"] == "repair_not_confirmed"


# ── P1 2: the planned port reaches the writer ────────────────────────────────


def test_the_planned_port_reaches_the_rule_writer(tmp_path, monkeypatch):
    if __import__("os").name != "nt":
        pytest.skip("run_firewall_repair shells out to powershell.exe")
    root = _script_dir(tmp_path)
    captured = _capture(monkeypatch, json.dumps({"repair": {"repaired": True}}))

    remote_server.run_firewall_repair(
        control_code_root=root,
        hashi_root=root,
        policy="strict_paired",
        scope={"remote_address": []},
        port=8791,
    )

    command = captured[0]
    assert "-Port" in command
    assert command[command.index("-Port") + 1] == "8791"
    # A strict scope without peers still reaches the writer as "no addresses".
    assert "-PairedAddress" not in command


# ── P1 2b: old-port rules of this instance are retired ───────────────────────


def _ctl_body() -> str:
    from remote.api import server as srv

    root = Path(srv.__file__).resolve().parents[2]
    return (root / "bin" / "hashi_remote_ctl.ps1").read_text(encoding="utf-8")


def test_stale_rules_are_named_by_this_instance_only():
    body = _ctl_body()
    assert "function Get-StaleRemoteTcpRuleNames {" in body
    assert '"HashiRemote_$(([string]$InstanceId).Trim())_TCP_"' in body
    assert '"$Prefix*"' in body


def test_a_strict_scope_without_peers_disables_the_stale_rules():
    body = _ctl_body()
    marker = "tcp_rule_stale_disabled:"
    assert marker in body
    # The disable loop sits before the early return of the no-peer branch.
    no_peer = body.index("tcp_rule_disabled_no_paired_peer")
    stale = body.index(marker)
    early_return = body.index("repaired = ($ErrorList.Count -eq 0)", no_peer)
    assert no_peer < stale < early_return


def test_the_normal_path_retires_the_stale_rules():
    body = _ctl_body()
    assert "tcp_rule_stale_removed:" in body
    assert "Remove-NetFirewallRule -PolicyStore ActiveStore -Name $StaleRule" in body
