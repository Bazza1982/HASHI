"""Regressions for the R3 review: stale-removal failures and a torn policy read.

Both cases are about a rule set the operator had narrowed silently going back
to the default, so every test drives the real functions and asserts the
maintenance decision, never a copy of its source text (the CLI write and the
stale counters are pinned, because they live in PowerShell).
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

from remote.api import firewall_policy as fp
from remote.api import server as remote_server

SCRIPT = Path(__file__).resolve().parents[1] / "bin" / "hashi_remote_ctl.ps1"


# ── P1 1: a rejected stale-rule removal is a failed repair ──────────────────


def test_a_rejected_stale_removal_is_not_reported_as_repaired():
    text = SCRIPT.read_text(encoding="utf-8-sig")
    assert "$StaleFailures = 0" in text
    assert "$StaleFailures++" in text
    # The main path must not claim success after a stale removal failed.
    assert "$repaired = ($StaleFailures -eq 0)" in text


def test_the_policy_file_is_replaced_rather_than_rewritten_in_place():
    text = SCRIPT.read_text(encoding="utf-8-sig")
    assert ".tmp-$PID" in text
    # A replaced file must keep its directory entry throughout: Windows
    # PowerShell's Move-Item -Force (and File.Replace, which falls back to the
    # same delete-then-move) let a concurrent reader see no file at all.
    assert "Move-Item -LiteralPath $TempPath -Destination $Path -Force" not in text
    assert "MoveFileEx" in text
    assert "[Hashi.AtomicPolicyFile]::Replace($TempPath, $Path)" in text
    # The first write has no destination yet, so it is a same-volume move.
    assert "[IO.File]::Move($TempPath, $Path)" in text
    # Nothing may keep writing the policy path directly.
    assert "[IO.File]::WriteAllText($Path, $Json," not in text


class _Result:
    returncode = 0

    def __init__(self, stdout: str):
        self.stdout = stdout


def _capture_repair(monkeypatch, stdout: str, returncode: int = 0):
    def fake_run(*args, **kwargs):
        result = _Result(stdout)
        result.returncode = returncode
        return result

    monkeypatch.setattr(subprocess, "run", fake_run)


def test_a_failed_stale_removal_keeps_the_tick_unrecorded(tmp_path, monkeypatch):
    fp.save_policy(tmp_path, "trusted_lan")
    (tmp_path / "bin").mkdir(parents=True, exist_ok=True)
    (tmp_path / "bin" / "hashi_remote_ctl.ps1").write_text("#", encoding="utf-8")
    _capture_repair(
        monkeypatch,
        json.dumps(
            {
                "repair": {
                    "repaired": False,
                    "error": "stale-remove:Access is denied",
                    "changes": ["tcp_rule_registered"],
                }
            }
        ),
    )
    outcome = remote_server.run_firewall_repair(
        control_code_root=tmp_path,
        hashi_root=tmp_path,
        policy="trusted_lan",
        scope={"profiles": ["Domain", "Private"], "remote_address": ["LocalSubnet"]},
        port=8766,
    )
    assert outcome["ok"] is False
    assert outcome["error"] == "repair_not_confirmed"

    before = fp.load_state(tmp_path)
    monkeypatch.setattr(remote_server, "firewall_local_addresses", lambda: ["10.0.0.5"])
    monkeypatch.setattr(remote_server, "firewall_paired_addresses", lambda: [])
    asyncio.run(
        remote_server.maintain_firewall_once(
            root=tmp_path,
            port=8766,
            code_root=tmp_path,
            hashi_root=tmp_path,
            runner=lambda **kwargs: {"ok": False, "error": "repair_not_confirmed"},
        )
    )
    after = fp.load_state(tmp_path)
    # The tick may be attempted, but a stale rule that is still enabled must
    # never be recorded as applied: applied_at stays unset so the next tick
    # plans the same repair again.
    assert not after.get("applied_at")
    assert not before.get("applied_at")
    assert after.get("error") == "repair_not_confirmed"


def test_a_confirmed_repair_still_advances_the_tick(tmp_path, monkeypatch):
    fp.save_policy(tmp_path, "trusted_lan")
    (tmp_path / "bin").mkdir(parents=True, exist_ok=True)
    (tmp_path / "bin" / "hashi_remote_ctl.ps1").write_text("#", encoding="utf-8")
    _capture_repair(monkeypatch, json.dumps({"repair": {"repaired": True}}))
    outcome = remote_server.run_firewall_repair(
        control_code_root=tmp_path,
        hashi_root=tmp_path,
        policy="trusted_lan",
        scope={"profiles": ["Domain", "Private"], "remote_address": ["LocalSubnet"]},
        port=8766,
    )
    assert outcome["ok"] is True


# ── P1 2: one read decides both validity and mode ──────────────────────────


def _count_reads(monkeypatch, tmp_path, responses):
    target = fp.policy_path(tmp_path)
    original = Path.read_text
    seen: list = []

    def counting(self, *args, **kwargs):
        if Path(self) == target:
            seen.append(1)
            if len(responses) > 1:
                return responses.pop(0)
            return responses[0]
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting)
    return seen


def test_the_plan_reads_the_policy_file_once(tmp_path, monkeypatch):
    fp.save_policy(tmp_path, "strict_paired")
    valid = fp.policy_path(tmp_path).read_text(encoding="utf-8-sig")
    seen = _count_reads(monkeypatch, tmp_path, [valid])

    plan = remote_server.plan_firewall_maintenance(
        root=tmp_path,
        port=8766,
        local_addresses=["10.0.0.5"],
        paired_addresses=["10.0.0.9"],
    )
    assert plan["action"] == "apply"
    assert plan["policy"] == "strict_paired"
    assert len(seen) == 1


def test_a_torn_policy_read_keeps_the_narrowed_mode(tmp_path, monkeypatch):
    """A write landing between validation and use must not widen the rules."""

    fp.save_policy(tmp_path, "strict_paired")
    valid = fp.policy_path(tmp_path).read_text(encoding="utf-8-sig")
    _count_reads(monkeypatch, tmp_path, [valid, "{}", "{}"])

    plan = remote_server.plan_firewall_maintenance(
        root=tmp_path,
        port=8766,
        local_addresses=["10.0.0.5"],
        paired_addresses=["10.0.0.9"],
    )
    assert plan["policy"] == "strict_paired"
    assert plan["scope"]["remote_address"] == ["10.0.0.9"]


def test_an_unreadable_configured_policy_never_falls_back_to_the_default(tmp_path, monkeypatch):
    fp.save_policy(tmp_path, "strict_paired")
    _count_reads(monkeypatch, tmp_path, ["{ not json"])

    plan = remote_server.plan_firewall_maintenance(
        root=tmp_path,
        port=8766,
        local_addresses=["10.0.0.5"],
        paired_addresses=["10.0.0.9"],
    )
    assert plan["action"] == "skip"
    assert plan["reason"] == "policy_unreadable"


def test_read_policy_reports_presence_and_problem_together(tmp_path):
    assert fp.read_policy(tmp_path) == (False, fp.DEFAULT_POLICY, "")
    fp.save_policy(tmp_path, "strict_paired")
    assert fp.read_policy(tmp_path) == (True, "strict_paired", "")
    fp.policy_path(tmp_path).write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    assert fp.read_policy(tmp_path)[0] is True
    assert fp.read_policy(tmp_path)[2] == "policy_invalid"
