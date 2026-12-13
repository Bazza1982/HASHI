"""Entry-point regression for the device-control worker installer.

The identity unit tests load ``Test-InteractiveTaskUser`` / ``Resolve-InteractiveTaskUser``
straight out of the AST, so a resolver that is *called before it is defined* still passes
there while the real installer aborts with ``CommandNotFoundException``. These tests run
the real script entry instead, with only the scheduled-task writes replaced by recorders.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "install_device_control_workers.ps1"

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows scheduled-task installer")

DRIVER = r"""
param(
    [string]$Script, [string]$Bridge, [string]$PythonwExe, [string]$Record,
    [string]$ConsoleUser, [string]$DesktopOwner, [string]$LogDir
)

# Record through the file system: ``$script:`` is dynamic in PowerShell and would point at
# the install script's own scope once it invokes these stubs.
function Register-ScheduledTask {
    param([Parameter(ValueFromRemainingArguments = $true)]$Rest)
    $Named = @{}
    for ($i = 0; $i -lt $Rest.Count; $i += 2) { $Named[[string]$Rest[$i]] = $Rest[$i + 1] }
    $Row = [pscustomobject]@{
        taskName  = [string]$Named['-TaskName']
        userId    = [string]$Named['-Principal'].UserId
        arguments = [string]$Named['-Action'].Arguments
    }
    ($Row | ConvertTo-Json -Compress) | Add-Content -LiteralPath $Record -Encoding UTF8
    $null
}
function Get-ScheduledTask { param([Parameter(ValueFromRemainingArguments = $true)]$Rest) $null }
function Stop-ScheduledTask { param([Parameter(ValueFromRemainingArguments = $true)]$Rest) $null }
function Start-ScheduledTask { param([Parameter(ValueFromRemainingArguments = $true)]$Rest) $null }
function New-ScheduledTaskAction { param([Parameter(ValueFromRemainingArguments = $true)]$Rest) [pscustomobject]@{ Execute = $Rest[1]; Arguments = $Rest[3] } }
function New-ScheduledTaskTrigger { param([Parameter(ValueFromRemainingArguments = $true)]$Rest) [pscustomobject]@{ Kind = 'trigger' } }
function New-ScheduledTaskPrincipal { param([Parameter(ValueFromRemainingArguments = $true)]$Rest) [pscustomobject]@{ UserId = $Rest[1] } }
function New-ScheduledTaskSettingsSet { param([Parameter(ValueFromRemainingArguments = $true)]$Rest) [pscustomobject]@{ Kind = 'settings' } }
function Get-CimInstance {
    param([string]$ClassName, [string]$Filter, [string]$ErrorAction)
    if ($ClassName -eq 'Win32_ComputerSystem') { [pscustomobject]@{ UserName = $ConsoleUser } }
    elseif ($ClassName -eq 'Win32_Process') { @([pscustomobject]@{ ProcessId = 4242 }) }
}
function Invoke-CimMethod {
    param([Parameter(ValueFromRemainingArguments = $true)]$Rest)
    $owner = if ($DesktopOwner) { $DesktopOwner } else { $ConsoleUser }
    $parts = $owner.Split('\', 2)
    [pscustomobject]@{ User = $parts[-1]; Domain = if ($parts.Count -gt 1) { $parts[0] } else { '' } }
}

$extra = @{}
if ($LogDir) { $extra['LogDir'] = $LogDir }
& $Script -BridgeHome $Bridge -PythonwExe $PythonwExe -ComputerOnly -BindHost '127.0.0.1' @extra 2>&1 | Out-Null
Write-Output 'ENTRY-OK'
"""


def _run_entry(
    tmp_path: Path,
    console_user: str,
    *,
    desktop_owner: str | None = None,
    log_dir: str | None = None,
) -> tuple[subprocess.CompletedProcess, list[dict]]:
    bridge = tmp_path / "bridge"
    bridge.mkdir(parents=True, exist_ok=True)
    (bridge / "agents.json").write_text(json.dumps({"global": {"instance_id": "testbox"}}), encoding="utf-8")
    pythonw = tmp_path / "pythonw.exe"
    pythonw.write_bytes(b"")
    driver = tmp_path / "driver.ps1"
    driver.write_text(DRIVER, encoding="utf-8")
    record = tmp_path / "tasks.jsonl"

    args = [
        "powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-File", str(driver),
        "-Script", str(SCRIPT),
        "-Bridge", str(bridge),
        "-PythonwExe", str(pythonw),
        "-Record", str(record),
        "-ConsoleUser", console_user,
        "-DesktopOwner", desktop_owner or console_user,
    ]
    if log_dir:
        args += ["-LogDir", log_dir]

    completed = subprocess.run(args, capture_output=True, text=True, timeout=180)
    tasks = []
    if record.exists():
        for line in record.read_text(encoding="utf-8-sig").splitlines():
            if line.strip():
                tasks.append(json.loads(line))
    return completed, tasks


def _current_identity() -> str:
    completed = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command",
         "[Security.Principal.WindowsIdentity]::GetCurrent().Name"],
        capture_output=True, text=True, timeout=60,
    )
    return completed.stdout.strip()


def _current_identity_owns_a_desktop() -> bool:
    identity = _current_identity().upper()
    return bool(identity) and not identity.startswith(("NT AUTHORITY", "NT SERVICE", "BUILTIN"))


def test_the_real_installer_entry_registers_a_task(tmp_path):
    completed, tasks = _run_entry(tmp_path, "LAB\\DeskUser")

    assert "CommandNotFoundException" not in (completed.stderr or ""), completed.stderr
    assert completed.returncode == 0, completed.stderr
    assert "ENTRY-OK" in completed.stdout
    assert [task["taskName"] for task in tasks] == ["HASHI-TESTBOX-DeviceControl-Computer"]
    assert tasks[0]["userId"] == "LAB\\DeskUser"


def test_an_elevated_install_on_another_account_binds_the_desktop_user_and_keeps_worker_logs(tmp_path):
    identity = _current_identity()
    completed, tasks = _run_entry(tmp_path, "LAB\\DeskUser", desktop_owner="LAB\\DeskUser")

    assert completed.returncode == 0, completed.stderr
    task = tasks[0]
    # The launching identity must not win over the account that owns the desktop.
    assert task["userId"] == "LAB\\DeskUser"
    if identity and identity.upper() != "LAB\\DESKUSER":
        assert task["userId"] != identity
    # The launching account's profile log directory must not be handed to another user.
    assert "--log-dir" not in task["arguments"], task["arguments"]


def test_an_explicit_log_directory_is_honoured_for_another_account(tmp_path):
    explicit = str(tmp_path / "shared-logs")
    completed, tasks = _run_entry(tmp_path, "LAB\\DeskUser", log_dir=explicit)

    assert completed.returncode == 0, completed.stderr
    assert "--log-dir" in tasks[0]["arguments"], tasks[0]["arguments"]
    assert explicit in tasks[0]["arguments"]


@pytest.mark.skipif(
    not _current_identity_owns_a_desktop(),
    reason="needs an installer that owns an interactive desktop (not a service identity)",
)
def test_an_install_owning_the_desktop_keeps_the_log_directory(tmp_path):
    identity = _current_identity()
    completed, tasks = _run_entry(tmp_path, identity)

    assert completed.returncode == 0, completed.stderr
    task = tasks[0]
    assert task["userId"] == identity
    assert "--log-dir" in task["arguments"], task["arguments"]
