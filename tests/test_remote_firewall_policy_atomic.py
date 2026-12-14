"""Windows regression: replacing an existing policy file is atomic for readers.

Windows PowerShell 5.1's ``Move-Item -Force`` deletes the destination before the
move, so a concurrent reader could find no policy file at all. The writer now
uses ``[IO.File]::Replace`` for an existing file and a same-volume move for the
first one; this test drives the real function under a live reader.

Windows cannot replace a file that a reader keeps open without delete sharing, so
the probe reader obeys the same contract as ``read_policy``: three attempts 20 ms
apart absorb the swap window, and only an unrecovered miss fails the run.
"""
import os
import pathlib
import subprocess
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPT = HERE / "remote_firewall_policy_atomic.ps1"


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell and NTFS replace semantics")
def test_replacing_an_existing_policy_stays_visible_to_a_concurrent_reader():
    completed = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT)],
        capture_output=True,
        text=True,
        timeout=180,
    )
    output = (completed.stdout or "") + (completed.stderr or "")
    assert completed.returncode == 0, output
    assert "missing=0" in output, output


def test_the_probe_reader_honours_the_same_retry_contract_as_read_policy():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "$Attempt -lt 3" in text
    assert "Start-Sleep -Milliseconds 20" in text
    assert "transient=" in text
