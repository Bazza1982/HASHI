"""The shipped CLI writer must not lose the policy file to a concurrent reader.

The probe drives ``Set-RemoteDeclaredFirewallPolicy`` straight out of
``bin/hashi_remote_ctl.ps1`` (AST extraction), so the swap path is the one an
operator runs, and reads with the same 3x20ms contract the product's
``read_policy`` uses.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PROBE = REPO_ROOT / "tests" / "remote_firewall_policy_cli_writer_atomic.ps1"


@pytest.mark.skipif(os.name != "nt", reason="Windows concurrency kernel semantics")
def test_the_real_cli_writer_never_hides_the_policy_from_a_contract_reader() -> None:
    assert PROBE.is_file(), f"missing probe: {PROBE}"
    completed = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(PROBE),
            "-RepoRoot",
            str(REPO_ROOT),
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )
    output = (completed.stdout or "") + (completed.stderr or "")
    assert completed.returncode == 0, output
    assert "missing=0" in output, output
    assert "bad=0" in output, output
