"""Task identity, self-recovery and repair for the device-control worker installer.

`scripts/install_device_control_workers.ps1` registers the Windows Browser Worker as a
scheduled task. When the installer runs from an elevated or SYSTEM context,
``WindowsIdentity::GetCurrent().Name`` reports SYSTEM, and the task used to bind the
worker to SYSTEM: the process then lives in session 0, isolated from the interactive
Chrome desktop that owns the real browser session.

These tests drive the extracted resolver directly (real PowerShell, real functions) and
pin the schedule the script registers: logon start plus a periodic top-up, one instance,
and a repair path for a task an earlier install bound to the wrong user.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "install_device_control_workers.ps1"

pytestmark = pytest.mark.skipif(
    os.name != "nt" or shutil.which("powershell") is None,
    reason="Windows PowerShell is required to exercise the installer",
)

DRIVER = r'''
param([string]$Script, [string]$Cases)
$errors = $null
$tokens = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Script, [ref]$tokens, [ref]$errors)
if ($errors.Count -gt 0) { throw "parse errors: $($errors[0].Message)" }
$wanted = @('Test-InteractiveTaskUser', 'Resolve-InteractiveTaskUser')
foreach ($fn in $ast.FindAll({ $args[0] -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true)) {
    if ($wanted -contains $fn.Name) { Invoke-Expression $fn.Extent.Text }
}
$results = @()
foreach ($case in ($Cases | ConvertFrom-Json)) {
    try {
        $resolved = Resolve-InteractiveTaskUser -CurrentUser $case.current -ConsoleUser $case.console -DesktopOwners @($case.owners)
        $results += [pscustomobject]@{ name = $case.name; user = $resolved; error = $null }
    }
    catch {
        $results += [pscustomobject]@{ name = $case.name; user = $null; error = [string]$_.Exception.Message }
    }
}
$results | ConvertTo-Json -Compress
'''


def _resolve(tmp_path: Path, cases: list[dict]) -> dict[str, dict]:
    driver = tmp_path / "driver.ps1"
    driver.write_text(DRIVER, encoding="utf-8")
    completed = subprocess.run(
        [
            "powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-File", str(driver), "-Script", str(SCRIPT), "-Cases", json.dumps(cases),
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr
    rows = json.loads(completed.stdout.strip().splitlines()[-1])
    return {row["name"]: row for row in rows}


def test_the_interactive_desktop_user_outranks_the_launching_identity(tmp_path):
    rows = _resolve(
        tmp_path,
        [
            {"name": "plain", "current": "CORP\\kqs", "console": "", "owners": []},
            {"name": "elevated", "current": "NT AUTHORITY\\SYSTEM", "console": "CORP\\barry", "owners": []},
            {"name": "elevated-owner-only", "current": "NT AUTHORITY\\SYSTEM", "console": "", "owners": ["CORP\\barry"]},
            {"name": "machine-account", "current": "CORP\\PC01$", "console": "CORP\\barry", "owners": []},
            # Run as administrator under a different account: the admin shell is a real
            # user, so filtering service identities does not help here.
            {"name": "run-as-another-admin", "current": "LAB\\InstallerAdmin", "console": "LAB\\DeskUser", "owners": ["LAB\\DeskUser"]},
        ],
    )

    assert rows["plain"]["user"] == "CORP\\kqs"
    assert rows["elevated"]["user"] == "CORP\\barry", rows["elevated"]
    assert rows["run-as-another-admin"]["user"] == "LAB\\DeskUser", rows["run-as-another-admin"]
    assert rows["elevated-owner-only"]["user"] == "CORP\\barry", rows["elevated-owner-only"]
    assert rows["machine-account"]["user"] == "CORP\\barry", rows["machine-account"]


def test_a_service_identity_is_never_bound_to_the_worker(tmp_path):
    rows = _resolve(
        tmp_path,
        [
            {"name": "local-service", "current": "NT AUTHORITY\\LOCAL SERVICE", "console": "NT AUTHORITY\\NETWORK SERVICE", "owners": []},
            {"name": "service-account", "current": "NT SERVICE\\HashiWorker", "console": "NT AUTHORITY\\SYSTEM", "owners": ["NT AUTHORITY\\SYSTEM"]},
        ],
    )

    for name in ("local-service", "service-account"):
        assert rows[name]["user"] is None, rows[name]
        assert "interactive desktop user" in rows[name]["error"]
        assert "instead of SYSTEM" in rows[name]["error"]


def test_the_schedule_starts_at_logon_relaunches_periodically_and_stays_single_instance():
    text = SCRIPT.read_text(encoding="utf-8")

    assert "New-ScheduledTaskTrigger -AtLogOn -User $TaskUser" in text
    assert "-RepetitionInterval (New-TimeSpan -Minutes 5)" in text
    assert "-RepetitionDuration (New-TimeSpan -Days 3650)" in text
    assert "-MultipleInstances IgnoreNew" in text
    assert "-RestartCount 3" in text
    # The schedule must never fall back to the launching identity.
    assert "-User $CurrentUser" not in text
    assert "-UserId $CurrentUser" not in text


def test_a_task_bound_to_system_is_repaired_on_reinstall():
    text = SCRIPT.read_text(encoding="utf-8")

    assert "$TaskUser = Resolve-InteractiveTaskUser -CurrentUser $CurrentUser" in text
    assert "$ExistingTask.Principal.UserId" in text
    assert "Repairing {0}: registered user" in text
    assert "-UserId $TaskUser" in text
