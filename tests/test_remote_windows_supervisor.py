from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
pytestmark = [
    pytest.mark.platform,
    pytest.mark.skipif(sys.platform != "win32", reason="Windows task launch contract"),
]


def _powershell(script: str):
    # A newly consulted task cmdlet must not autoload a module over scenario
    # doubles and accidentally mutate the real scheduler.
    isolation = r"""
Import-Module ScheduledTasks -ErrorAction Stop
function Get-ScheduledTask { param($TaskName, $ErrorAction) $null }
function Register-ScheduledTask { throw 'Unmocked task registration' }
function Set-ScheduledTask { throw 'Unmocked task update' }
function Start-ScheduledTask { throw 'Unmocked task start' }
function Stop-ScheduledTask { }
function Enable-ScheduledTask { throw 'Unmocked task enable' }
function Disable-ScheduledTask { throw 'Unmocked task disable' }
$global:TaskSecurity = @{}
$global:TaskSecurityWrites = @()
function New-Object {
    [CmdletBinding(DefaultParameterSetName='Net')]
    param(
        [Parameter(Position=0, ParameterSetName='Net')][string]$TypeName,
        [Parameter(Position=1, ParameterSetName='Net')][object[]]$ArgumentList,
        [Parameter(ParameterSetName='Net')][System.Collections.IDictionary]$Property,
        [Parameter(Mandatory=$true, ParameterSetName='Com')][string]$ComObject
    )
    if ($PSCmdlet.ParameterSetName -eq 'Net') {
        return Microsoft.PowerShell.Utility\New-Object @PSBoundParameters
    }
    if ($ComObject -ne 'Schedule.Service') { throw 'Unmocked COM activation' }
    $Folder = [pscustomobject]@{}
    $Folder | Add-Member ScriptMethod GetTask {
        param($Name)
        if (-not $global:TaskSecurity.ContainsKey($Name)) {
            $global:TaskSecurity[$Name] = 'O:BAG:SYD:(A;;FA;;;SY)(A;;FA;;;BA)'
        }
        $Task = [pscustomobject]@{Name=$Name}
        $Task | Add-Member ScriptMethod GetSecurityDescriptor {
            param($Sections)
            $global:TaskSecurity[$this.Name]
        }
        $Task | Add-Member ScriptMethod SetSecurityDescriptor {
            param($Sddl, $Flags)
            $Before = [Security.AccessControl.RawSecurityDescriptor]::new($global:TaskSecurity[$this.Name])
            $Before.DiscretionaryAcl = [Security.AccessControl.RawSecurityDescriptor]::new($Sddl).DiscretionaryAcl
            $global:TaskSecurity[$this.Name] = $Before.GetSddlForm([Security.AccessControl.AccessControlSections]::All)
            $global:TaskSecurityWrites += [pscustomobject]@{Name=$this.Name;Flags=$Flags}
        }
        $Task
    }
    $Scheduler = [pscustomobject]@{Folder=$Folder}
    $Scheduler | Add-Member ScriptMethod Connect {}
    $Scheduler | Add-Member ScriptMethod GetFolder {
        param($Path)
        if ($Path -ne '\') { throw 'Unexpected task folder' }
        $this.Folder
    }
    $Scheduler
}
function Unregister-ScheduledTask { throw 'Unmocked task deletion' }
"""
    encoded = base64.b64encode((isolation + script).encode("utf-16-le")).decode("ascii")
    env = os.environ.copy()
    # Platform contract fixtures own their exact instance/task inputs.  Do not
    # inherit the HASHI instance that happens to be running the test process.
    for name in (
        "HASHI_INSTANCE_ID",
        "HASHI_REMOTE_TASK_USER",
        "HASHI_REMOTE_MAX_TERMINAL_LEVEL",
        "HASHI_REMOTE_DISCOVERY",
        "HASHI_REMOTE_PORT",
        "HASHI_REMOTE_NO_TLS",
    ):
        env.pop(name, None)
    return subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-EncodedCommand",
            encoded,
        ],
        capture_output=True, text=True, timeout=30, env=env,
    )


def _ps_string(value):
    return "'" + str(value).replace("'", "''") + "'"


def _stub_fixed_lifecycle_setup(root):
    # These scenarios exercise Remote process/ACL/discovery, not task deployment.
    # The real actuator, split roots and task ACL upgrade have their own native tests.
    (root / "bin").mkdir(exist_ok=True)
    (root / "bin/hashi_restart_ctl.ps1").write_text(
        "param($Action, $HashiRoot, $CodeRoot, $Python, $TaskUserId, $TriggerUserId)\n"
        "if ($Action -ne 'ensure') { throw 'Unexpected lifecycle operation' }\n",
        encoding="utf-8",
    )


def _scm_doubles(*, reject_account=False, reject_account_calls=(), existing=None):
    """PowerShell doubles for the SCM, CIM and service-key surface.

    The doubles keep one state record per service name so the tests can assert
    what a real SCM would report after each step: image path, account, start
    mode and the per-service SID.
    """
    seed_lines = []
    for name, state in (existing or {}).items():
        seed_lines.append(
            f"$global:Services[{_ps_string(name)}] = [pscustomobject]@{{"
            f"PathName={_ps_string(state['path'])};"
            f"StartupType={_ps_string(state['startup_type'])};"
            f"StartMode={_ps_string(state['start_mode'])};"
            f"StartName={_ps_string(state['start_name'])};"
            f"Status={_ps_string(state.get('status', 'Stopped'))};"
            "SidType=0;NonCrash=0;Sid="
            + _ps_string(state.get("sid", "S-1-5-80-1-1-1-1-1"))
            + "}"
        )
    seeds = "".join(line + chr(10) for line in seed_lines)
    return (
        "$global:Services = @{}" + chr(10)
        + seeds
        + """
$global:ScCalls = @()
$global:NewServiceCalls = @()
$global:RejectAccount = __REJECT__
$global:ServiceEvents = @()
$global:RejectAccountCalls = @(__REJECT_CALLS__)
$global:AccountSetCalls = 0
function Get-Service {
    param($Name, $ErrorAction)
    $State = $global:Services[$Name]
    if ($null -ne $State) {
        [pscustomobject]@{ Name=$Name; Status=$State.Status; StartType=$State.StartupType; DisplayName='HASHI Remote' }
    }
}
function New-Service {
    param($Name, $BinaryPathName, $StartupType, $DisplayName, $Description)
    $Mode = if ([string]$StartupType -eq 'Automatic') { 'Auto' } elseif ([string]$StartupType -eq 'Manual') { 'Manual' } else { 'Disabled' }
    $Sum = 0
    foreach ($Ch in $Name.ToCharArray()) { $Sum = ($Sum * 31 + [int]$Ch) % 1000000007 }
    $global:Services[$Name] = [pscustomobject]@{
        PathName = [string]$BinaryPathName
        StartupType = [string]$StartupType
        StartMode = $Mode
        StartName = 'NT AUTHORITY\\LocalSystem'
        Status = 'Stopped'
        SidType = 0
        NonCrash = 0
        Sid = "S-1-5-80-$Sum-1111-2222-3333-4444"
    }
    $global:NewServiceCalls += [pscustomobject]@{
        Name = $Name
        StartupType = [string]$StartupType
        PathName = [string]$BinaryPathName
    }
}
function Set-Service { param($Name, $StartupType) }
function Start-Service {
    param($Name, $ErrorAction)
    $global:ServiceEvents += "start:$Name"
    $global:Services[$Name].Status = 'Running'
}
function Stop-Service {
    param($Name, [switch]$Force, $ErrorAction)
    $global:ServiceEvents += "stop:$Name"
    $global:Services[$Name].Status = 'Stopped'
}
function Start-Sleep { param([int]$Milliseconds) }
function Get-CimInstance {
    param($ClassName, $Filter, $ErrorAction)
    if ($ClassName -ne 'Win32_Service') { return }
    $State = @($global:Services.Values)[0]
    $Key = @($global:Services.Keys)[0]
    foreach ($Candidate in $global:Services.Keys) {
        if ($Filter -like "*'$Candidate'*") { $Key = $Candidate; $State = $global:Services[$Candidate] }
    }
    if ($null -eq $State) { return }
    [pscustomobject]@{
        Name = $Key
        PathName = $State.PathName
        StartMode = $State.StartMode
        StartName = $State.StartName
        State = $State.Status
    }
}
function Get-ItemProperty {
    param($Path, $Name, $ErrorAction)
    $Key = Split-Path -Leaf $Path
    $State = $global:Services[$Key]
    if ($null -eq $State) { return }
    if ($Name -eq 'FailureActionsOnNonCrashFailures') { return [pscustomobject]@{ FailureActionsOnNonCrashFailures=$State.NonCrash } }
    if ($Name -eq 'ServiceSidType') { return [pscustomobject]@{ ServiceSidType=$State.SidType } }
}
function sc.exe {
    param([Parameter(ValueFromRemainingArguments = $true)]$Rest)
    $global:ScCalls += ($Rest -join ' ')
    $Verb = [string]$Rest[0]
    $Target = [string]$Rest[1]
    $State = $global:Services[$Target]
    switch ($Verb) {
        'config' {
            $Index = [array]::IndexOf($Rest, 'obj=')
            if ($Index -ge 0) {
                $global:AccountSetCalls += 1
                if ($global:RejectAccount -or
                    $global:RejectAccountCalls -contains $global:AccountSetCalls) {
                    $global:LASTEXITCODE = 5; return
                }
                if ($null -ne $State) { $State.StartName = ([string]$Rest[$Index + 1]).Trim('"') }
            }
            $StartIndex = [array]::IndexOf($Rest, 'start=')
            if ($StartIndex -ge 0 -and $null -ne $State) {
                $Mode = [string]$Rest[$StartIndex + 1]
                $State.StartMode = if ($Mode -eq 'auto') { 'Auto' } elseif ($Mode -eq 'demand') { 'Manual' } else { 'Disabled' }
            }
        }
        'failure' { }
        'failureflag' { if ($null -ne $State) { $State.NonCrash = 1 } }
        'sidtype' { if ($null -ne $State) { $State.SidType = 1 } }
        'showsid' { if ($null -ne $State) { "SERVICE SID: $($State.Sid)" } }
        'delete' { $global:Services.Remove($Target) }
    }
    $global:LASTEXITCODE = 0
}
"""
    ).replace(
        "__REJECT_CALLS__", ",".join(str(call) for call in reject_account_calls)
    ).replace("__REJECT__", "$true" if reject_account else "$false")


@pytest.mark.parametrize("separate_home", [False, True])
@pytest.mark.parametrize("existing_home", ["missing", "same", "other"])
def test_remote_registration_installs_a_service_account_service_and_retires_the_logon_task(
    tmp_path, separate_home, existing_home, service_readable_python,
):
    python = service_readable_python if existing_home == "same" else sys.executable
    root = tmp_path / "hashi restart boundary"
    remote = root / "remote"
    remote.mkdir(parents=True)
    (root / "agents.json").write_text(
        json.dumps({"global": {"instance_id": "SUPERVISOR-CONTRACT"}}),
        encoding="utf-8",
    )
    shutil.copyfile(
        ROOT / "remote/supervisor_identity.py",
        remote / "supervisor_identity.py",
    )
    # The service entrypoint is resolved next to the code root and must exist.
    (remote / "service.py").write_text("# entrypoint\n", encoding="utf-8")
    if separate_home:
        (remote / "supervisor_identity.py").unlink()
    else:
        (root / "bin").mkdir()
        for filename in ("hashi_restart_ctl.ps1", "hashi_restart_task_runner.ps1", "bridge_ctl.ps1"):
            shutil.copyfile(ROOT / "bin" / filename, root / "bin" / filename)
        (root / "remote" / "service.py").write_text("# entrypoint\n", encoding="utf-8")
    code_arguments = f" -CodeRoot {_ps_string(ROOT)}" if separate_home else ""
    captured = tmp_path / "registered-state.json"
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
$global:RegisteredTasks = @()
$global:RetiredTasks = @()
{_scm_doubles()}
function Get-ScheduledTask {{
    param($TaskName, $ErrorAction)
    if ($TaskName -eq 'HashiRemote-supervisor-contract' -and '{existing_home}' -ne 'missing') {{
        $Directory = if ('{existing_home}' -eq 'same') {{ {_ps_string(root)} }} else {{ {_ps_string(tmp_path / 'other')} }}
        [pscustomobject]@{{
            TaskName=$TaskName
            State='Ready'
            Actions=@([pscustomobject]@{{WorkingDirectory=$Directory}})
            Principal=[pscustomobject]@{{UserId='CONTRACT\\operator'}}
        }}
    }}
}}
function Stop-ScheduledTask {{ param($TaskName) $global:RetiredTasks += "stop:$TaskName" }}
function Unregister-ScheduledTask {{
    param($TaskName, [switch]$Confirm)
    $global:RetiredTasks += "unregister:$TaskName"
}}
function New-ScheduledTaskAction {{
    param($Execute, $Argument, $WorkingDirectory)
    [pscustomobject]@{{Execute=$Execute; Arguments=$Argument; WorkingDirectory=$WorkingDirectory}}
}}
function New-ScheduledTaskTrigger {{ [pscustomobject]@{{Kind='logon'}} }}
function New-ScheduledTaskSettingsSet {{ [pscustomobject]@{{}} }}
function New-ScheduledTaskPrincipal {{
    param($UserId, $LogonType, $RunLevel)
    [pscustomobject]@{{UserId=$UserId; LogonType=$LogonType; RunLevel=[string]$RunLevel}}
}}
function New-ScheduledTask {{
    param($Action, $Trigger, $Settings, $Principal)
    [pscustomobject]@{{Actions=@($Action); Trigger=$Trigger; Principal=$Principal}}
}}
function Register-ScheduledTask {{
    param($TaskName, $InputObject, [switch]$Force, $ErrorAction)
    $global:RegisteredTasks += [pscustomobject]@{{
        TaskName=$TaskName
        Action=@($InputObject.Actions)[0]
        Principal=$InputObject.Principal
    }}
}}
function Invoke-RestMethod {{
    param($Method, $Uri, $TimeoutSec)
    [pscustomobject]@{{
        status='ready';
        instance=[pscustomobject]@{{instance_id='SUPERVISOR-CONTRACT'}};
        discovery=[pscustomobject]@{{
            state='ready_empty'; readiness='ready'; peer_count=0;
            trusted_peer_count=0; trust_state='no_peers';
            backends=@([pscustomobject]@{{advertising=$true; browsing=$true}})
        }}
    }}
}}
& {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} register -HashiRoot {_ps_string(root)} -Python {_ps_string(python)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE' -NoTls -Port 18999{code_arguments}
[pscustomobject]@{{
    Tasks=$global:RegisteredTasks
    Created=$global:NewServiceCalls
    Registered=$global:Services
    ScCalls=$global:ScCalls
    Retired=$global:RetiredTasks
    TaskSecurity=$global:TaskSecurity
}} | ConvertTo-Json -Depth 8 | Set-Content -Encoding UTF8 -LiteralPath {_ps_string(captured)}
""")

    if existing_home == "other":
        assert result.returncode != 0
        assert not captured.exists()
        assert "does not match this instance home" in result.stderr
        return
    assert result.returncode == 0, result.stderr
    state = json.loads(captured.read_text(encoding="utf-8-sig"))
    tasks = state["Tasks"]
    if isinstance(tasks, dict):
        tasks = [tasks]
    by_name = {task["TaskName"]: task for task in tasks}

    # The supervisor itself is a real Windows service, not a logon task.
    created = state["Created"]
    if isinstance(created, dict):
        created = [created]
    assert len(created) == 1
    service = created[0]
    assert "HashiRemote-supervisor-contract" == service["Name"]
    # It is created disabled: nothing may start it before the account, the
    # recovery policy and the per-instance delegation are verified.
    assert service["StartupType"] == "Disabled"
    assert service["PathName"].startswith(f'"{python}" ')
    assert "service.py" in service["PathName"]
    assert "--service-name HashiRemote-supervisor-contract" in service["PathName"]
    encoded = service["PathName"].split("--remote-args-base64 ", 1)[1].strip()
    remote_args = json.loads(base64.b64decode(encoded).decode("utf-8"))
    assert "--supervised" in remote_args
    assert remote_args[remote_args.index("--instance-id") + 1] == "SUPERVISOR-CONTRACT"
    assert remote_args[remote_args.index("--hashi-root") + 1] == str(root)
    # The supervisor runs as a built-in service account, never LocalSystem:
    # peer terminal commands inherit this identity.
    assert "-Credential" not in service["PathName"]
    config = [call for call in state["ScCalls"] if call.startswith("config ")]
    assert len(config) == (3 if existing_home == "same" else 2)
    assert 'obj= "NT AUTHORITY\\LocalService"' in config[0]
    assert "password=" in config[0]
    registered = state["Registered"]["HashiRemote-supervisor-contract"]
    assert registered["StartName"] == "NT AUTHORITY\\LocalService"
    assert registered["PathName"] == service["PathName"]
    # Boot start is enabled last, after identity, recovery and delegation.
    assert config[-1].split()[-1] == "auto"
    assert registered["StartMode"] == "Auto"
    assert registered["SidType"] == 1

    # Restart-on-failure parity with the retired task definition, and the flag
    # that makes SCM honour it for a reported (non-crash) start failure.
    assert any(call.startswith("failure HashiRemote-supervisor-contract ") for call in state["ScCalls"])
    assert any(
        call.startswith("failureflag HashiRemote-supervisor-contract ")
        and call.rstrip().endswith("1")
        for call in state["ScCalls"]
    )

    # The logon-triggered task must be retired so a second supervisor cannot
    # compete for the same port after somebody logs on.
    retired = state["Retired"]
    if existing_home == "missing":
        # Nothing to retire on a host that never registered the logon task.
        assert retired == []
    else:
        assert "stop:HashiRemote-supervisor-contract" in retired
        assert "unregister:HashiRemote-supervisor-contract" in retired

    # Fixed actuator tasks keep their Highest run level and named identity.
    assert set(by_name) == {
        "HashiRestart-supervisor-contract",
        "HashiRuntime-supervisor-contract",
    }
    if separate_home:
        assert "service.py" in service["PathName"]
    restart = by_name["HashiRestart-supervisor-contract"]
    runtime = by_name["HashiRuntime-supervisor-contract"]
    assert restart["Principal"]["RunLevel"] == "Highest"
    assert runtime["Principal"]["RunLevel"] == "Highest"
    # The service account may start (not edit) both fixed definitions: the
    # delegated mask is read plus execute, which is what SCM needs to run a
    # task and too little to rewrite its command line.
    security = state["TaskSecurity"]
    # The delegation names this instance's own service SID, not the shared
    # LocalService account: two instances on one host stay separated.
    instance_sid = registered["Sid"].lower()
    assert instance_sid.startswith("s-1-5-80-")
    for name in ("HashiRestart-supervisor-contract", "HashiRuntime-supervisor-contract"):
        descriptor = security[name].lower()
        assert f"0x1200a9;;;{instance_sid}" in descriptor
        assert "0x1200a9;;;ls" not in descriptor
    assert "hashi_restart_task_runner.ps1" in restart["Action"]["Arguments"]
    assert "HashiRuntime-supervisor-contract" in restart["Action"]["Arguments"]
    assert "bridge_ctl.ps1" in runtime["Action"]["Arguments"]
    assert "-Action start" in runtime["Action"]["Arguments"]
    assert str(root) in restart["Action"]["Arguments"]


@pytest.mark.parametrize("configure", ["register", "ensure"])
def test_fixed_restart_actuator_triggers_only_its_registered_definition(
    tmp_path, configure,
):
    root = tmp_path / "hashi exact restart"
    remote = root / "remote"
    remote.mkdir(parents=True)
    (root / "agents.json").write_text(
        json.dumps({"global": {"instance_id": "RESTART-EXACT"}}),
        encoding="utf-8",
    )
    shutil.copyfile(
        ROOT / "remote/supervisor_identity.py",
        remote / "supervisor_identity.py",
    )
    started = tmp_path / "started-task.txt"
    security = tmp_path / "task-security.json"
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
$global:RegisteredTasks = @{{}}
$global:DurationWrites = 0
function New-ScheduledTaskAction {{
    param($Execute, $Argument, $WorkingDirectory)
    [pscustomobject]@{{Execute=$Execute; Arguments=$Argument; WorkingDirectory=$WorkingDirectory}}
}}
function New-ScheduledTaskSettingsSet {{
    param($ExecutionTimeLimit)
    [pscustomobject]@{{ExecutionTimeLimit=[Xml.XmlConvert]::ToString([TimeSpan]$ExecutionTimeLimit)}}
}}
function New-ScheduledTaskPrincipal {{
    param($UserId, $LogonType, $RunLevel)
    [pscustomobject]@{{UserId=$UserId; LogonType=$LogonType; RunLevel=[string]$RunLevel}}
}}
function New-ScheduledTask {{
    param($Action, $Settings, $Principal)
    [pscustomobject]@{{Actions=@($Action); Principal=$Principal; Settings=$Settings}}
}}
function Register-ScheduledTask {{
    param($TaskName, $InputObject, [switch]$Force, $ErrorAction)
    $global:RegisteredTasks[$TaskName] = $InputObject
}}
function Set-ScheduledTask {{
    param($TaskName, $Settings, $ErrorAction)
    if ($TaskName -ne 'HashiRestart-restart-exact') {{ throw 'Unexpected task settings update' }}
    $global:RegisteredTasks[$TaskName].Settings = $Settings
    $global:DurationWrites++
}}
function Get-ScheduledTask {{ param($TaskName, $ErrorAction) $global:RegisteredTasks[$TaskName] }}
function Start-ScheduledTask {{
    param($TaskName, $ErrorAction)
    Set-Content -Encoding UTF8 -LiteralPath {_ps_string(started)} -Value $TaskName
    if ($TaskName -eq 'HashiRestart-restart-exact') {{
        $RequestPath = Join-Path {_ps_string(root)} 'state/instance/cold-restart/request.json'
        $Request = Get-Content -LiteralPath $RequestPath -Raw | ConvertFrom-Json
        @{{
            schema=1; operation_id=[string]$Request.operation_id;
            instance_id='RESTART-EXACT'; state='launch_accepted';
            evidence=@{{core_pid=1234}}
        }} | ConvertTo-Json -Depth 5 -Compress |
            Set-Content -Encoding UTF8 -LiteralPath ([string]$Request.receipt_path)
    }}
}}
& {_ps_string(ROOT / 'bin/hashi_restart_ctl.ps1')} register -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)}
if ('{configure}' -eq 'ensure') {{
    # Existing valid tasks created elevated may lack the Limited user's ACE.
    $global:TaskSecurity = @{{}}
    $global:TaskSecurityWrites = @()
    $global:RegisteredTasks['HashiRestart-restart-exact'].Settings.ExecutionTimeLimit = 'PT10M'
    & {_ps_string(ROOT / 'bin/hashi_restart_ctl.ps1')} ensure -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)}
}}
$FirstWrites = $global:TaskSecurityWrites.Count
& {_ps_string(ROOT / 'bin/hashi_restart_ctl.ps1')} ensure -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)}
[pscustomobject]@{{
    Sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    Tasks=@($global:RegisteredTasks.Keys | ForEach-Object {{
        $Name = $_
        $Descriptor = [Security.AccessControl.RawSecurityDescriptor]::new(
            $(if ($global:TaskSecurity.ContainsKey($Name)) {{ $global:TaskSecurity[$Name] }} else {{ 'O:BAG:SYD:(A;;FA;;;SY)(A;;FA;;;BA)' }})
        )
        [pscustomobject]@{{Name=$Name;Owner=$Descriptor.Owner.Value;Group=$Descriptor.Group.Value;Aces=@($Descriptor.DiscretionaryAcl | ForEach-Object {{ [pscustomobject]@{{Sid=$_.SecurityIdentifier.Value;Mask=$_.AccessMask}} }})}}
    }})
    FirstWrites=$FirstWrites
    Writes=@($global:TaskSecurityWrites)
    RestartLimit=$global:RegisteredTasks['HashiRestart-restart-exact'].Settings.ExecutionTimeLimit
    DurationWrites=$global:DurationWrites
}} | ConvertTo-Json -Depth 8 | Set-Content -Encoding UTF8 -LiteralPath {_ps_string(security)}
& {_ps_string(ROOT / 'bin/hashi_restart_ctl.ps1')} trigger -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)}
""")

    assert result.returncode == 0, result.stderr
    assert started.read_text(encoding="utf-8-sig").strip() == "HashiRestart-restart-exact"
    access = json.loads(security.read_text(encoding="utf-8-sig"))
    assert access["RestartLimit"] == "PT5M"
    assert access["DurationWrites"] == (1 if configure == "ensure" else 0)
    assert access["FirstWrites"] == 2
    assert len(access["Writes"]) == 2  # A second ensure must not rewrite the ACL.
    assert {w["Name"] for w in access["Writes"]} == {
        "HashiRestart-restart-exact", "HashiRuntime-restart-exact",
    }
    assert all(w["Flags"] == 16 for w in access["Writes"])
    for task in access["Tasks"]:
        assert task["Owner"] == "S-1-5-32-544" and task["Group"] == "S-1-5-18"
        aces = {a["Sid"]: a["Mask"] for a in task["Aces"]}
        assert aces[access["Sid"]] == 0x120089  # Read delegation, no task editing.
        assert aces["S-1-5-18"] == 0x1F01FF
        assert aces["S-1-5-32-544"] == 0x1F01FF


def test_fixed_tasks_let_the_service_trigger_but_not_edit(tmp_path):
    root = tmp_path / "hashi trigger delegation"
    remote = root / "remote"
    remote.mkdir(parents=True)
    (root / "agents.json").write_text(
        json.dumps({"global": {"instance_id": "TRIGGER-DELEGATION"}}),
        encoding="utf-8",
    )
    shutil.copyfile(
        ROOT / "remote/supervisor_identity.py",
        remote / "supervisor_identity.py",
    )
    security = tmp_path / "trigger-security.json"
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
$global:RegisteredTasks = @{{}}
$global:TaskSecurity = @{{}}
$global:TaskSecurityWrites = @()
function New-ScheduledTaskAction {{
    param($Execute, $Argument, $WorkingDirectory)
    [pscustomobject]@{{Execute=$Execute; Arguments=$Argument; WorkingDirectory=$WorkingDirectory}}
}}
function New-ScheduledTaskSettingsSet {{
    param($ExecutionTimeLimit)
    [pscustomobject]@{{ExecutionTimeLimit=[Xml.XmlConvert]::ToString([TimeSpan]$ExecutionTimeLimit)}}
}}
function New-ScheduledTaskPrincipal {{
    param($UserId, $LogonType, $RunLevel)
    [pscustomobject]@{{UserId=$UserId; LogonType=$LogonType; RunLevel=[string]$RunLevel}}
}}
function New-ScheduledTask {{
    param($Action, $Settings, $Principal)
    [pscustomobject]@{{Actions=@($Action); Principal=$Principal; Settings=$Settings}}
}}
function Register-ScheduledTask {{
    param($TaskName, $InputObject, [switch]$Force, $ErrorAction)
    $global:RegisteredTasks[$TaskName] = $InputObject
}}
function Get-ScheduledTask {{ param($TaskName, $ErrorAction) $global:RegisteredTasks[$TaskName] }}
function Set-ScheduledTask {{ param($TaskName, $Settings, $ErrorAction) }}
& {_ps_string(ROOT / 'bin/hashi_restart_ctl.ps1')} register -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)} `
    -TaskUserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -TriggerUserId 'S-1-5-19'
$FirstWrites = $global:TaskSecurityWrites.Count
& {_ps_string(ROOT / 'bin/hashi_restart_ctl.ps1')} ensure -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)} `
    -TaskUserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -TriggerUserId 'S-1-5-19'
[pscustomobject]@{{
    FirstWrites=$FirstWrites
    Writes=$global:TaskSecurityWrites.Count
    Tasks=@($global:TaskSecurity.Keys | ForEach-Object {{
        $Descriptor = [Security.AccessControl.RawSecurityDescriptor]::new($global:TaskSecurity[$_])
        [pscustomobject]@{{
            Name=$_
            Aces=@($Descriptor.DiscretionaryAcl | ForEach-Object {{
                [pscustomobject]@{{Sid=$_.SecurityIdentifier.Value; Mask=$_.AccessMask}}
            }})
        }}
    }})
}} | ConvertTo-Json -Depth 8 | Set-Content -Encoding UTF8 -LiteralPath {_ps_string(security)}
""")

    assert result.returncode == 0, result.stderr
    observed = json.loads(security.read_text(encoding="utf-8-sig"))
    tasks = observed["Tasks"]
    if isinstance(tasks, dict):
        tasks = [tasks]
    assert {task["Name"] for task in tasks} == {
        "HashiRestart-trigger-delegation",
        "HashiRuntime-trigger-delegation",
    }
    for task in tasks:
        delegated = [ace for ace in task["Aces"] if ace["Sid"] == "S-1-5-19"]
        assert len(delegated) == 1, task
        # Read plus execute: SCM can start the fixed definition, and the
        # delegated principal still cannot rewrite it.
        assert delegated[0]["Mask"] == 0x1200A9  # Read plus execute, no write.
    # A second ensure must not add another ACE.
    assert observed["Writes"] == observed["FirstWrites"]


@pytest.mark.parametrize("health_mode", ["ready", "local-ready", "foreign", "failed-agent"])
def test_restart_runner_stops_core_then_starts_separate_runtime_task(tmp_path, health_mode):
    root = tmp_path / "hashi restart runner"
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True)
    (root / "agents.json").write_text(
        json.dumps({"global": {"workbench_port": 18891, "instance_id": "RESTART-EXACT"}}),
        encoding="utf-8",
    )
    stopped = tmp_path / "stopped.txt"
    started = tmp_path / "started.txt"
    log = tmp_path / "restart.log"
    receipt = root / "state" / "instance" / "cold-restart" / "receipt.json"
    request = receipt.with_name("request.json")
    request.parent.mkdir(parents=True)
    request.write_text(
        json.dumps(
            {
                "schema": 1,
                "operation_id": "b" * 32,
                "instance_id": "RESTART-EXACT",
                "code_root": str(root),
                "hashi_root": str(root),
                "receipt_path": str(receipt),
                "requested_at": "2026-11-15T00:00:00Z",
                "deadline_epoch_ms": int(time.time() * 1000) + 20_000,
            }
        ),
        encoding="utf-8",
    )
    (bin_dir / "bridge_ctl.ps1").write_text(
        "param([string]$Action, [string]$BridgeHome)\n"
        f"Set-Content -LiteralPath {_ps_string(stopped)} -Value $Action\n"
        "if ($Action -ne 'stop') { exit 9 }\n"
        "exit 0\n",
        encoding="utf-8",
    )

    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
$global:RuntimeTaskObject = [pscustomobject]@{{State=3; LastTaskResult=0}}
$global:TaskFolder = [pscustomobject]@{{}}
$global:TaskFolder | Add-Member -MemberType ScriptMethod -Name GetTask -Value {{
    param($TaskName) $global:RuntimeTaskObject
}}
$global:Scheduler = [pscustomobject]@{{}}
$global:Scheduler | Add-Member -MemberType ScriptMethod -Name Connect -Value {{}}
$global:Scheduler | Add-Member -MemberType ScriptMethod -Name GetFolder -Value {{
    param($Path) $global:TaskFolder
}}
$global:HealthCalls = 0
function New-Object {{ param($ComObject) $global:Scheduler }}
function Start-ScheduledTask {{
    param($TaskName, $ErrorAction)
    $global:RuntimeTaskObject.State = 4
    Set-Content -LiteralPath {_ps_string(started)} -Value $TaskName
    @{{
        schema=1; operation_id=('b' * 32);
        instance_id=$(if ('{health_mode}' -eq 'foreign') {{'OTHER'}} else {{'RESTART-EXACT'}});
        state='launch_accepted'; evidence=@{{core_pid=1234}}
    }} | ConvertTo-Json -Depth 5 -Compress |
        Set-Content -Encoding UTF8 -LiteralPath {_ps_string(receipt)}
}}
function Stop-ScheduledTask {{ param($TaskName, $ErrorAction) $global:RuntimeTaskObject.State = 3 }}
function Start-Sleep {{ param($Seconds, $Milliseconds) }}
function Invoke-RestMethod {{
    param($Uri, $Method, $TimeoutSec)
    $global:HealthCalls++
    [pscustomobject]@{{
        ok=$true
        instance_id=$(if ('{health_mode}' -eq 'foreign') {{ 'OTHER' }} else {{ 'RESTART-EXACT' }})
        ready=($global:HealthCalls -ge 2 -and '{health_mode}' -ne 'local-ready' -and '{health_mode}' -ne 'failed-agent')
        status=$(if ($global:HealthCalls -ge 2 -and '{health_mode}' -eq 'foreign') {{ 'ready' }} else {{ 'degraded' }})
        startup=[pscustomobject]@{{
            services_ready=($global:HealthCalls -ge 2)
            failed_agents=$(if ('{health_mode}' -eq 'failed-agent') {{ 1 }} else {{ 0 }})
        }}
    }}
}}
& {_ps_string(ROOT / 'bin/hashi_restart_task_runner.ps1')} `
    -HashiRoot {_ps_string(root)} `
    -CodeRoot {_ps_string(root)} `
    -LogPath {_ps_string(log)} `
    -RuntimeTaskName 'HashiRuntime-restart-exact'
exit $LASTEXITCODE
""")

    if health_mode == "foreign":
        assert result.returncode != 0
        assert "identity mismatch" in log.read_text(encoding="utf-8-sig")
        return
    assert result.returncode == 0, result.stderr
    assert stopped.read_text(encoding="utf-8-sig").strip() == "stop"
    assert started.read_text(encoding="utf-8-sig").strip() == (
        "HashiRuntime-restart-exact"
    )
    assert "launch accepted" in log.read_text(encoding="utf-8-sig")


def test_bridge_controller_does_not_swallow_process_termination_errors():
    text = (ROOT / "bin/bridge_ctl.ps1").read_text(encoding="utf-8")
    stop_block = text.split("function Stop-BridgeProcesses", 1)[1].split(
        "function Remove-StaleFiles", 1
    )[0]

    assert "Stop-Process -Id $procId -Force -ErrorAction Stop" in stop_block
    assert "$killFailures +=" in stop_block
    assert "Process termination reported errors" in stop_block
    assert "Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue" not in stop_block


def test_bridge_launch_acceptance_allows_only_selected_launcher_or_direct_base_child():
    result = _powershell(rf"""
$Tokens = $null
$ParseErrors = $null
$Ast = [System.Management.Automation.Language.Parser]::ParseFile(
    {_ps_string(ROOT / 'bin/bridge_ctl.ps1')}, [ref]$Tokens, [ref]$ParseErrors)
if ($ParseErrors.Count) {{ throw ($ParseErrors | Out-String) }}
$Functions = $Ast.FindAll({{
    param($Node) $Node -is [System.Management.Automation.Language.FunctionDefinitionAst]
}}, $false)
. ([scriptblock]::Create(($Functions | ForEach-Object {{ $_.Extent.Text }}) -join [Environment]::NewLine))
$global:ProcessTable = @{{
    700 = [pscustomobject]@{{ProcessId=700;ParentProcessId=600;ExecutablePath='C:\runtime\core\Scripts\python.exe'}}
    701 = [pscustomobject]@{{ProcessId=701;ParentProcessId=700;ExecutablePath='C:\runtime\base\python.exe'}}
    702 = [pscustomobject]@{{ProcessId=702;ParentProcessId=999;ExecutablePath='C:\runtime\base\python.exe'}}
    703 = [pscustomobject]@{{ProcessId=703;ParentProcessId=700;ExecutablePath='C:\foreign\python.exe'}}
}}
function Get-CimInstance {{
    param($ClassName, $Filter, $ErrorAction)
    if ($ClassName -ne 'Win32_Process' -or $Filter -notmatch '(\d+)$') {{ return $null }}
    return $global:ProcessTable[[int]$Matches[1]]
}}
$Approved = @('C:\runtime\core\Scripts\python.exe', 'C:\runtime\base\python.exe')
[ordered]@{{
    selected_launcher = Test-CoreLaunchProcess -CandidatePid 700 -LauncherPid 700 -ApprovedImages $Approved
    venv_base_child = Test-CoreLaunchProcess -CandidatePid 701 -LauncherPid 700 -ApprovedImages $Approved
    unrelated_parent = Test-CoreLaunchProcess -CandidatePid 702 -LauncherPid 700 -ApprovedImages $Approved
    foreign_image = Test-CoreLaunchProcess -CandidatePid 703 -LauncherPid 700 -ApprovedImages $Approved
}} | ConvertTo-Json -Compress
""")
    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    assert observed == {
        "selected_launcher": True,
        "venv_base_child": True,
        "unrelated_parent": False,
        "foreign_image": False,
    }


def test_bridge_selected_venv_expands_only_to_its_declared_base_image(tmp_path):
    environment = tmp_path / "core"
    selected = environment / "Scripts" / "python.exe"
    base = tmp_path / "base"
    selected.parent.mkdir(parents=True)
    base.mkdir()
    selected.write_bytes(b"launcher")
    (base / "python.exe").write_bytes(b"base")
    (environment / "pyvenv.cfg").write_text(
        f"home = {base}\ninclude-system-site-packages = false\n", encoding="utf-8"
    )
    result = _powershell(f"""
$Tokens = $null
$ParseErrors = $null
$Ast = [System.Management.Automation.Language.Parser]::ParseFile(
    {_ps_string(ROOT / 'bin/bridge_ctl.ps1')}, [ref]$Tokens, [ref]$ParseErrors)
if ($ParseErrors.Count) {{ throw ($ParseErrors | Out-String) }}
$Function = $Ast.Find({{
    param($Node) $Node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $Node.Name -eq 'Get-ApprovedCoreProcessImages'
}}, $false)
. ([scriptblock]::Create($Function.Extent.Text))
@(Get-ApprovedCoreProcessImages -SelectedExecutable {_ps_string(selected)}) |
    ConvertTo-Json -Compress
""")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [str(selected), str(base / "python.exe")]


def test_bridge_checks_core_receipt_before_treating_launcher_exit_as_rejection():
    text = (ROOT / "bin/bridge_ctl.ps1").read_text(encoding="utf-8")
    start = text.split("function Start-Bridge", 1)[1].split(
        "function Show-Status", 1
    )[0]
    assert start.index("$BridgePid = Get-BridgePid") < start.index(
        "if ($Launcher.HasExited)"
    )


@pytest.mark.parametrize("expired", [False, True])
def test_bridge_consumes_active_request_and_discards_expired_stale_request(
    tmp_path, expired
):
    code = tmp_path / "code"
    home = tmp_path / "home"
    request = home / "state" / "instance" / "cold-restart" / "request.json"
    receipt = request.with_name("receipt.json")
    request.parent.mkdir(parents=True)
    code.mkdir()
    request.write_text(
        json.dumps(
            {
                "schema": 1,
                "operation_id": "a" * 32,
                "instance_id": "HASHI4",
                "code_root": str(code),
                "hashi_root": str(home),
                "receipt_path": str(receipt),
                "deadline_epoch_ms": int(time.time() * 1000)
                + (-1000 if expired else 30_000),
            }
        ),
        encoding="utf-8",
    )
    result = _powershell(f"""
$Tokens = $null
$ParseErrors = $null
$Ast = [System.Management.Automation.Language.Parser]::ParseFile(
    {_ps_string(ROOT / 'bin/bridge_ctl.ps1')}, [ref]$Tokens, [ref]$ParseErrors)
if ($ParseErrors.Count) {{ throw ($ParseErrors | Out-String) }}
$Function = $Ast.Find({{
    param($Node) $Node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $Node.Name -eq 'Get-StartupRequest'
}}, $false)
. ([scriptblock]::Create($Function.Extent.Text))
$StartupRequestPath = {_ps_string(request)}
$BridgeHome = {_ps_string(home)}
$ProjectDir = {_ps_string(code)}
$InstanceId = 'HASHI4'
$Value = Get-StartupRequest
[ordered]@{{
    is_null = $null -eq $Value
    request_exists = Test-Path -LiteralPath $StartupRequestPath
    operation_id = if ($null -eq $Value) {{ $null }} else {{ [string]$Value.operation_id }}
}} | ConvertTo-Json -Compress
""")
    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    assert observed["request_exists"] is False
    assert observed["is_null"] is expired
    assert observed["operation_id"] == (None if expired else "a" * 32)


def test_graceful_stop_counts_process_scan_time_in_wait_budget():
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
$Tokens = $null
$Errors = $null
$Ast = [System.Management.Automation.Language.Parser]::ParseFile(
    {_ps_string(ROOT / 'bin/bridge_ctl.ps1')}, [ref]$Tokens, [ref]$Errors)
if ($Errors.Count) {{ throw ($Errors | Out-String) }}
$Function = $Ast.Find({{
    param($Node) $Node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $Node.Name -eq 'Invoke-GracefulShutdown'
}}, $false)
. ([scriptblock]::Create($Function.Extent.Text))
function Invoke-RestMethod {{ }}
function Write-Log {{ }}
$script:Scans = 0
function Get-BridgeProcesses {{
    $script:Scans++
    if ($script:Scans -eq 1) {{
        Start-Sleep -Milliseconds 1100
        return @{{123='still running'}}
    }}
    return @{{}}
}}
$stopped = Invoke-GracefulShutdown -TimeoutSeconds 2
@{{stopped=$stopped; scans=$script:Scans}} | ConvertTo-Json -Compress
""")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"stopped": False, "scans": 1}


@pytest.mark.parametrize("explicit_gateway,old_gateway", [(False, False), (True, False), (False, True)])
def test_bridge_controller_launches_qualified_core_with_gateway_and_scoped_logs(tmp_path, explicit_gateway, old_gateway):
    root = tmp_path / "hashi start with spaces"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    qualified_core = root / "qualified Core" / "python.exe"
    (scripts / "resolve_launch_runtime.py").write_text(
        f"print({str(qualified_core)!r})\n", encoding="utf-8"
    )
    captured = tmp_path / "launch.json"
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
$Tokens = $null
$ParseErrors = $null
$Ast = [System.Management.Automation.Language.Parser]::ParseFile(
    {_ps_string(ROOT / 'bin/bridge_ctl.ps1')}, [ref]$Tokens, [ref]$ParseErrors)
if ($ParseErrors.Count) {{ throw ($ParseErrors | Out-String) }}
$Functions = $Ast.FindAll({{
    param($Node) $Node -is [System.Management.Automation.Language.FunctionDefinitionAst]
}}, $false)
. ([scriptblock]::Create(($Functions | ForEach-Object {{ $_.Extent.Text }}) -join [Environment]::NewLine))
$ProjectDir = {_ps_string(root)}
$BridgeHome = $ProjectDir
$MainScript = Join-Path $ProjectDir 'main.py'
$PythonExe = {_ps_string(sys.executable)}
$global:Launched = $false
$global:Stopped = $false
function Get-BridgeProcesses {{
    if ($global:Launched) {{ @{{123=@{{Name='python.exe'}}}} }}
    elseif (-not $global:Stopped -and [bool]::Parse('{old_gateway}')) {{
        @{{122=@{{Cmd='python main.py --api-gateway'}}}}
    }} else {{ @{{}} }}
}}
function Test-LockFileHeld {{ $false }}
function Stop-BridgeProcesses {{ $global:Stopped = $true; $true }}
function Remove-StaleFiles {{ }}
function Get-ResumeAgentNames {{ @('alpha', 'beta space') }}
function Start-Sleep {{ }}
function Start-Process {{
    param($FilePath, $ArgumentList, $WorkingDirectory, $WindowStyle,
          $RedirectStandardOutput, $RedirectStandardError, [switch]$PassThru)
    @{{FilePath=$FilePath; Arguments=$ArgumentList; Directory=$WorkingDirectory;
      WindowStyle=$WindowStyle; Stdout=$RedirectStandardOutput; Stderr=$RedirectStandardError}} |
        ConvertTo-Json | Set-Content -Encoding UTF8 -LiteralPath {_ps_string(captured)}
    $global:Launched = $true
    [pscustomobject]@{{HasExited=$false}}
}}
# Exercise the real restart dispatch with no old Core command-line evidence.
$Action = 'restart'
$Resume = $true
$Force = $false
$ApiGateway = [bool]::Parse('{explicit_gateway}')
$Dispatch = $Ast.EndBlock.Statements |
    Where-Object {{ $_ -is [System.Management.Automation.Language.SwitchStatementAst] }}
& ([scriptblock]::Create($Dispatch.Extent.Text))
""")
    assert result.returncode == 0, result.stderr
    launch = json.loads(captured.read_text(encoding="utf-8-sig"))
    assert launch["FilePath"] == str(qualified_core)
    assert launch["Directory"] == str(root)
    assert launch["WindowStyle"] == "Hidden"

    # Exercise native Windows argv parsing, including spaces in both roots and Agents.
    import ctypes
    argc = ctypes.c_int()
    parser = ctypes.windll.shell32.CommandLineToArgvW
    parser.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    parser.restype = ctypes.POINTER(ctypes.c_wchar_p)
    argv = parser("python.exe " + launch["Arguments"], ctypes.byref(argc))
    try:
        arguments = [argv[index] for index in range(argc.value)][1:]
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(argv, ctypes.c_void_p))
    assert arguments == [
        "-I", "-B", str(root / "main.py"), "--bridge-home", str(root),
        "--agents", "alpha", "beta space",
    ] + (["--api-gateway"] if explicit_gateway or old_gateway else [])
    assert Path(launch["Stdout"]).parent == root / "logs"
    assert Path(launch["Stderr"]).parent == root / "logs"
    assert launch["Stdout"] != launch["Stderr"]


@pytest.mark.parametrize("root_name", ["hashi", "hashi space 测试"])
def test_registered_service_preserves_module_arguments_and_root_paths(tmp_path, root_name):
    root = tmp_path / root_name
    remote = root / "remote"
    remote.mkdir(parents=True)
    (root / "agents.json").write_text(
        json.dumps(
            {
                "global": {
                    "instance_id": "SUPERVISOR-TEST",
                    "display_name": "Supervisor Test",
                    "workbench_port": 18891,
                }
            }
        ),
        encoding="utf-8",
    )
    (remote / "identity_cache_probe.py").write_text("VALUE = 1\n", encoding="utf-8")
    (remote / "supervisor_identity.py").write_text(
        "import identity_cache_probe, runpy\n"
        f"runpy.run_path({str(ROOT / 'remote/supervisor_identity.py')!r}, run_name='__main__')\n",
        encoding="utf-8",
    )
    (remote / "service.py").write_text("# entrypoint\n", encoding="utf-8")
    captured = tmp_path / "service.json"
    # Capture the real controller's SCM image path without registering a service.
    register = _powershell(f"""
$ErrorActionPreference = 'Stop'
{_scm_doubles()}
& {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} register -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE' -Port 18999 -NoTls
[pscustomobject]@{{ Created=$global:NewServiceCalls; Registered=$global:Services }} |
    ConvertTo-Json -Depth 8 | Set-Content -Encoding UTF8 -LiteralPath {_ps_string(captured)}
""")
    assert register.returncode == 0, register.stderr
    assert not (remote / "__pycache__").exists()  # Identity preflight must preserve a sealed base too.
    state = json.loads(captured.read_text(encoding="utf-8-sig"))
    created = state["Created"]
    if isinstance(created, dict):
        created = [created]
    service = created[0]
    assert service["Name"] == "HashiRemote-supervisor-test"
    # The image path is installed disabled and only enabled once the account,
    # the recovery policy and the delegation have been verified.
    assert service["StartupType"] == "Disabled"
    assert state["Registered"]["HashiRemote-supervisor-test"]["StartMode"] == "Auto"

    # Exercise native Windows argv parsing, including spaces and non-ASCII in
    # the root: the SCM image path must survive intact.
    import ctypes
    argc = ctypes.c_int()
    parser = ctypes.windll.shell32.CommandLineToArgvW
    parser.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    parser.restype = ctypes.POINTER(ctypes.c_wchar_p)
    argv = parser(service["PathName"], ctypes.byref(argc))
    try:
        arguments = [argv[index] for index in range(argc.value)]
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(argv, ctypes.c_void_p))
    assert arguments[0] == sys.executable
    assert arguments[1] == "-B"
    assert arguments[2] == str(remote / "service.py")
    assert arguments[3:7] == [
        "--service-name", "HashiRemote-supervisor-test", "--hashi-root", str(root),
    ]
    assert arguments[7] == "--remote-args-base64"
    assert json.loads(base64.b64decode(arguments[8]).decode("utf-8")) == [
        "--hashi-root", str(root), "--supervised",
        "--log-file", str(root / "logs" / "hashi-remote-supervisor.log"),
        "--instance-id", "SUPERVISOR-TEST",
        "--display-name", "Supervisor Test",
        "--workbench-port", "18891",
        "--no-tls", "--port", "18999",
    ]


def test_legacy_task_runner_keeps_python_module_switch(tmp_path):
    (tmp_path / "legacy_probe.py").write_text(
        "import sys, json\n"
        "print(json.dumps({'args': sys.argv[1:], 'bytecode_disabled': sys.dont_write_bytecode}))\n",
        encoding="utf-8",
    )
    log = tmp_path / "legacy.log"
    result = _powershell(f"""
& {_ps_string(ROOT / 'bin/hashi_remote_task_runner.ps1')} -Python {_ps_string(sys.executable)} -HashiRoot {_ps_string(tmp_path)} -LogPath {_ps_string(log)} -PythonArgs '-m legacy_probe --help'
exit $LASTEXITCODE
""")
    assert result.returncode == 0, result.stderr
    data = log.read_bytes()
    assert not data.startswith(b"\xff\xfe")
    text = data.decode("utf-8-sig")
    assert json.loads(text.strip()) == {"args": ["--help"], "bytecode_disabled": True}
    assert not (tmp_path / "__pycache__").exists()


def test_task_runner_bounds_one_long_utf8_execution_and_preserves_exit_code(tmp_path):
    remote = tmp_path / "remote"
    remote.mkdir()
    (remote / "__init__.py").write_text("", encoding="utf-8")
    (remote / "__main__.py").write_text(
        "import sys\n"
        "for index in range(40):\n"
        "    sys.stdout.write(f'chunk-{index:03d}-' + ('x' * 65520) + '\\n')\n"
        "sys.stdout.write('oversized-' + ('🌸' * 300000) + '\\n')\n"
        "sys.stdout.write('STDOUT_UTF8_🌸_测试\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stderr.write('STDERR_UTF8_🌸_测试\\n')\n"
        "sys.stderr.flush()\n"
        "raise SystemExit(23)\n",
        encoding="utf-8",
    )
    logs = tmp_path / "logs"
    logs.mkdir()
    primary = logs / "hashi-remote-supervisor.log"
    launcher = logs / "hashi-remote-launcher.log"
    arguments = base64.b64encode(
        json.dumps(
            [
                "-B",
                "-m",
                "remote",
                "--hashi-root",
                str(tmp_path),
                "--supervised",
                "--log-file",
                str(primary),
            ]
        ).encode("utf-8")
    ).decode("ascii")

    result = _powershell(f"""
& {_ps_string(ROOT / 'bin/hashi_remote_task_runner.ps1')} -Python {_ps_string(sys.executable)} -HashiRoot {_ps_string(tmp_path)} -CodeRoot {_ps_string(tmp_path)} -LogPath {_ps_string(primary)} -PythonArgsBase64 {_ps_string(arguments)}
exit $LASTEXITCODE
""")

    assert result.returncode == 23, result.stderr
    retained = [launcher, Path(f"{launcher}.1"), Path(f"{launcher}.2")]
    assert all(path.exists() for path in retained)
    assert all(0 < path.stat().st_size <= 1024 * 1024 for path in retained)
    decoded = [path.read_bytes().decode("utf-8") for path in retained]
    retained_text = "".join(decoded)
    assert "STDOUT_UTF8_🌸_测试" in retained_text
    assert "STDERR_UTF8_🌸_测试" in retained_text
    assert not primary.exists()


def test_legacy_remote_task_adopts_process_owned_bounded_log(tmp_path):
    remote = tmp_path / "remote"
    remote.mkdir()
    (remote / "__init__.py").write_text("", encoding="utf-8")
    (remote / "__main__.py").write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "Path('received.json').write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
        "print('LEGACY_REMOTE_LAUNCHED', flush=True)\n",
        encoding="utf-8",
    )
    logs = tmp_path / "logs"
    logs.mkdir()
    primary = logs / "hashi-remote-supervisor.log"
    launcher = logs / "hashi-remote-launcher.log"
    launcher.write_bytes(b"x" * (1024 * 1024 + 1))
    arguments = base64.b64encode(
        json.dumps(
            [
                "-B",
                "-m",
                "remote",
                "--hashi-root",
                str(tmp_path),
                "--supervised",
            ]
        ).encode("utf-8")
    ).decode("ascii")

    result = _powershell(f"""
& {_ps_string(ROOT / 'bin/hashi_remote_task_runner.ps1')} -Python {_ps_string(sys.executable)} -HashiRoot {_ps_string(tmp_path)} -CodeRoot {_ps_string(tmp_path)} -LogPath {_ps_string(primary)} -PythonArgsBase64 {_ps_string(arguments)}
exit $LASTEXITCODE
""")

    assert result.returncode == 0, result.stderr
    received = json.loads((tmp_path / "received.json").read_text(encoding="utf-8"))
    assert received[-2:] == ["--log-file", str(primary)]
    assert "LEGACY_REMOTE_LAUNCHED" in launcher.read_text(encoding="utf-8-sig")
    assert (logs / "hashi-remote-launcher.log.1").stat().st_size == 1024 * 1024
    assert not primary.exists()


def test_register_propagates_service_registration_failure(tmp_path):
    root = tmp_path / "hashi denied"
    remote = root / "remote"
    remote.mkdir(parents=True)
    (root / "agents.json").write_text(
        json.dumps({"global": {"instance_id": "SUPERVISOR-DENIED"}}),
        encoding="utf-8",
    )
    shutil.copyfile(
        ROOT / "remote/supervisor_identity.py", remote / "supervisor_identity.py"
    )
    (remote / "service.py").write_text("# entrypoint\n", encoding="utf-8")
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
function Get-Service {{ param($Name, $ErrorAction) }}
function New-Service {{ throw 'REGISTRATION_DENIED' }}
function sc.exe {{
    param([Parameter(ValueFromRemainingArguments = $true)]$Rest)
    $global:LASTEXITCODE = 0
}}
& {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} register -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE'
""")
    assert result.returncode != 0
    assert "Registered Remote service" not in result.stdout
    assert "REGISTRATION_DENIED" in result.stderr


def test_register_grants_secrets_access_to_the_service_principal(tmp_path):
    root = tmp_path / "hashi cross account"
    remote = root / "remote"
    remote.mkdir(parents=True)
    (root / "agents.json").write_text(
        json.dumps({"global": {"instance_id": "SUPERVISOR-ACL"}}),
        encoding="utf-8",
    )
    shutil.copyfile(
        ROOT / "remote/supervisor_identity.py", remote / "supervisor_identity.py"
    )
    (remote / "service.py").write_text("# entrypoint\n", encoding="utf-8")
    secrets_path = root / "secrets.json"
    secrets_path.write_text('{"hashi_remote_shared_token":"test-only"}\n', encoding="utf-8")
    # Start from an ACL that deliberately excludes LocalSystem: the Windows
    # service account must be granted access by registration itself.
    sid = subprocess.run(
        ["whoami.exe", "/user", "/fo", "csv", "/nh"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip().split(",")[-1].strip().strip('"')
    subprocess.run(
        ["icacls.exe", str(secrets_path), "/inheritance:r", "/grant:r", f"*{sid}:(F)"],
        capture_output=True,
        text=True,
        check=True,
    )
    # Simulate the previous release: the shared LocalService account used to
    # hold FullControl here and the migration has to take it back.
    subprocess.run(
        ["icacls.exe", str(secrets_path), "/grant", "*S-1-5-19:(F)"],
        capture_output=True,
        text=True,
        check=True,
    )
    before = subprocess.run(
        ["icacls.exe", str(secrets_path)], capture_output=True, text=True, check=True
    ).stdout
    assert "NT AUTHORITY\\LOCAL SERVICE:(F)" in before

    captured = tmp_path / "service.json"
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
{_scm_doubles()}
& {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} register -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE'
[pscustomobject]@{{ Created=$global:NewServiceCalls; Registered=$global:Services }} |
    ConvertTo-Json -Depth 8 | Set-Content -Encoding UTF8 -LiteralPath {_ps_string(captured)}
""")

    assert result.returncode == 0, result.stderr
    state = json.loads(captured.read_text(encoding="utf-8-sig"))
    created = state["Created"]
    if isinstance(created, dict):
        created = [created]
    service = created[0]
    # No -Credential is supplied; the installed account is the built-in
    # LocalService, so peer commands cannot run with machine authority, and the
    # definition is only enabled for boot after that account was verified.
    assert service["StartupType"] == "Disabled"
    registered = next(iter(state["Registered"].values()))
    assert registered["StartName"] == "NT AUTHORITY\\LocalService"
    assert registered["StartMode"] == "Auto"
    acl = subprocess.run(
        ["icacls.exe", str(secrets_path)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    # The credential belongs to this instance's own service SID. Handing it to
    # the shared LocalService account would give every instance on the host
    # FullControl over every other instance's secrets.json.
    assert f"{registered['Sid']}:(F)" in acl, acl
    assert "NT AUTHORITY\\LOCAL SERVICE" not in acl, acl
    assert "Everyone:" not in acl and "BUILTIN\\Users:" not in acl


@pytest.mark.parametrize("admin_only_access", [False, True])
def test_restart_keeps_existing_readable_secrets_acl_for_current_principal(tmp_path, admin_only_access):
    import ctypes
    if admin_only_access and not ctypes.windll.shell32.IsUserAnAdmin():
        pytest.skip("Elevated setup versus Limited runtime ACL boundary")
    root = tmp_path / "hashi protected secrets"
    remote = root / "remote"
    remote.mkdir(parents=True)
    _stub_fixed_lifecycle_setup(root)
    (root / "agents.json").write_text(
        json.dumps({"global": {"instance_id": "SUPERVISOR-ACL"}}),
        encoding="utf-8",
    )
    (root / "secrets.json").write_text(
        '{"hashi_remote_shared_token":"test-only"}\n',
        encoding="utf-8",
    )
    shutil.copyfile(
        ROOT / "remote/supervisor_identity.py", remote / "supervisor_identity.py"
    )
    staged = tmp_path / "staged"
    (staged / "bin").mkdir(parents=True)
    (staged / "tools").mkdir()
    shutil.copyfile(
        ROOT / "bin/hashi_remote_ctl.ps1",
        staged / "bin/hashi_remote_ctl.ps1",
    )
    if admin_only_access:
        shutil.copyfile(ROOT / "tools/private_files.py", staged / "tools/private_files.py")
    else:
        (staged / "tools/private_files.py").write_text(
            "raise SystemExit('ACL_HELPER_CALLED')\n", encoding="utf-8",
        )
    observed = tmp_path / "acl-observed.json"
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
$Secrets = {_ps_string(root / 'secrets.json')}
if ('{admin_only_access}' -eq 'True') {{
    $Acl = New-Object System.Security.AccessControl.FileSecurity
    $Acl.SetAccessRuleProtection($true, $false)
    foreach ($SidText in @('S-1-5-18', 'S-1-5-32-544')) {{
        $Sid = New-Object System.Security.Principal.SecurityIdentifier($SidText)
        $Acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule($Sid, 'FullControl', 'Allow')))
    }}
    Set-Acl -LiteralPath $Secrets -AclObject $Acl
}} else {{
    $Acl = Get-Acl -LiteralPath $Secrets
    $Sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
    $Acl.SetAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule($Sid, 'FullControl', 'Allow')))
    $ServiceSid = New-Object System.Security.Principal.SecurityIdentifier('S-1-5-19')
    $Acl.SetAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule($ServiceSid, 'FullControl', 'Allow')))
    Set-Acl -LiteralPath $Secrets -AclObject $Acl
}}
$Before = (Get-Acl -LiteralPath $Secrets).Sddl
function Get-CimInstance {{ @() }}
function Stop-ScheduledTask {{ param($TaskName) }}
function Start-ScheduledTask {{ param($TaskName) }}
function Invoke-RestMethod {{
    param($Method, $Uri, $TimeoutSec)
    [pscustomobject]@{{
        ok=$true; status='ready';
        instance=[pscustomobject]@{{instance_id='SUPERVISOR-ACL'}};
        discovery=[pscustomobject]@{{
            state='ready_empty'; readiness='ready'; peer_count=0;
            trusted_peer_count=0; trust_state='no_peers';
            backends=@([pscustomobject]@{{advertising=$true; browsing=$true}})
        }}
    }}
}}
# No service definition exists in this scenario, so the identity that runs
# Remote is the one the retired logon task uses. LocalService stands in for an
# operator account that an admin-only ACL does not cover yet.
& {_ps_string(staged / 'bin/hashi_remote_ctl.ps1')} restart -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE'
$After = Get-Acl -LiteralPath $Secrets
$CurrentSid = [string][System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$Allowed = @($After.Access | Where-Object {{
    [string]$_.IdentityReference.Translate([System.Security.Principal.SecurityIdentifier]).Value -eq $CurrentSid -and
    $_.AccessControlType -eq 'Allow' -and
    ($_.FileSystemRights -band [System.Security.AccessControl.FileSystemRights]::FullControl) -eq [System.Security.AccessControl.FileSystemRights]::FullControl
}}).Count -gt 0
[pscustomobject]@{{before=$Before;after=$After.Sddl;allowed=$Allowed}} | ConvertTo-Json | Set-Content -Encoding UTF8 -LiteralPath {_ps_string(observed)}
""")

    assert result.returncode == 0, result.stderr
    assert "ACL_HELPER_CALLED" not in result.stderr
    acl = json.loads(observed.read_text(encoding="utf-8-sig"))
    assert acl["allowed"] is True
    assert (acl["before"] != acl["after"]) is admin_only_access


def test_restart_retires_only_exact_instance_remote_processes(tmp_path):
    root = tmp_path / "hashi space 测试"
    other = tmp_path / "other instance"
    remote = root / "remote"
    remote.mkdir(parents=True)
    _stub_fixed_lifecycle_setup(root)
    (root / "agents.json").write_text(
        json.dumps({"global": {"instance_id": "SUPERVISOR-TEST"}}), encoding="utf-8"
    )
    shutil.copyfile(ROOT / "remote/supervisor_identity.py", remote / "supervisor_identity.py")
    stopped = tmp_path / "stopped.jsonl"
    started = tmp_path / "started.txt"
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
$global:RemoteRows = @(
    [pscustomobject]@{{ProcessId=101; ParentProcessId=100; Name='python.exe'; CommandLine='python -m remote --hashi-root "{root}" --supervised'}},
    [pscustomobject]@{{ProcessId=100; ParentProcessId=99; Name='powershell.exe'; CommandLine='powershell -File "{ROOT / "bin/hashi_remote_task_runner.ps1"}" -HashiRoot "{root}"'}},
    [pscustomobject]@{{ProcessId=202; ParentProcessId=201; Name='python.exe'; CommandLine='python -m remote --hashi-root "{other}" --supervised'}}
)
function Get-CimInstance {{ param($ClassName) @($global:RemoteRows) }}
function Stop-ScheduledTask {{ param($TaskName) }}
function Start-ScheduledTask {{ param($TaskName) Set-Content -LiteralPath {_ps_string(started)} -Value $TaskName }}
function Invoke-RestMethod {{
    param($Method, $Uri, $TimeoutSec)
    [pscustomobject]@{{
        ok=$true; status='ready';
        instance=[pscustomobject]@{{instance_id='SUPERVISOR-TEST'}};
        discovery=[pscustomobject]@{{
            state='ready_empty'; readiness='ready'; peer_count=0;
            trusted_peer_count=0; trust_state='no_peers';
            backends=@([pscustomobject]@{{advertising=$true; browsing=$true}})
        }}
    }}
}}
function Stop-Process {{
    param([int]$Id, [switch]$Force)
    Add-Content -LiteralPath {_ps_string(stopped)} -Value $Id
    $global:RemoteRows = @($global:RemoteRows | Where-Object {{ [int]$_.ProcessId -ne $Id }})
}}
& {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} restart -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE'
""")
    assert result.returncode == 0, result.stderr
    assert stopped.read_text(encoding="utf-8-sig").splitlines() == ["101", "100"]
    assert started.read_text(encoding="utf-8-sig").strip() == "HashiRemote-supervisor-test"


def test_restart_waits_for_force_terminated_process_to_leave_cim(tmp_path):
    root = tmp_path / "hashi delayed exit"
    remote = root / "remote"
    remote.mkdir(parents=True)
    _stub_fixed_lifecycle_setup(root)
    (root / "agents.json").write_text(
        json.dumps({"global": {"instance_id": "SUPERVISOR-DELAYED"}}),
        encoding="utf-8",
    )
    shutil.copyfile(
        ROOT / "remote/supervisor_identity.py", remote / "supervisor_identity.py"
    )
    started = tmp_path / "delayed-started.txt"
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
$global:SleepCalls = 0
$global:RemoteRows = @(
    [pscustomobject]@{{ProcessId=303; ParentProcessId=302; Name='python.exe'; CommandLine='python -m remote --hashi-root "{root}" --supervised'}}
)
function Get-CimInstance {{
    param($ClassName)
    if ($global:SleepCalls -ge 18) {{ @() }} else {{ @($global:RemoteRows) }}
}}
function Start-Sleep {{
    param([int]$Milliseconds)
    $global:SleepCalls++
}}
function Stop-ScheduledTask {{ param($TaskName) }}
function Start-ScheduledTask {{
    param($TaskName)
    Set-Content -LiteralPath {_ps_string(started)} -Value $TaskName
}}
function Invoke-RestMethod {{
    param($Method, $Uri, $TimeoutSec)
    [pscustomobject]@{{
        ok=$true; status='ready';
        instance=[pscustomobject]@{{instance_id='SUPERVISOR-DELAYED'}};
        discovery=[pscustomobject]@{{
            state='ready_empty'; readiness='ready'; peer_count=0;
            trusted_peer_count=0; trust_state='no_peers';
            backends=@([pscustomobject]@{{advertising=$true; browsing=$true}})
        }}
    }}
}}
function Stop-Process {{ param([int]$Id, [switch]$Force) }}
& {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} restart -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE'
""")
    assert result.returncode == 0, result.stderr
    assert started.read_text(encoding="utf-8-sig").strip() == (
        "HashiRemote-supervisor-delayed"
    )


def test_start_rejects_reachable_remote_with_degraded_discovery(tmp_path):
    root = tmp_path / "hashi degraded"
    remote = root / "remote"
    remote.mkdir(parents=True)
    _stub_fixed_lifecycle_setup(root)
    (root / "agents.json").write_text(
        json.dumps({"global": {"instance_id": "SUPERVISOR-DEGRADED"}}),
        encoding="utf-8",
    )
    shutil.copyfile(
        ROOT / "remote/supervisor_identity.py", remote / "supervisor_identity.py"
    )
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
function Start-ScheduledTask {{ param($TaskName) }}
function Start-Sleep {{ param([int]$Milliseconds) }}
function Invoke-RestMethod {{
    param($Method, $Uri, $TimeoutSec)
    [pscustomobject]@{{
        ok=$true; status='degraded';
        instance=[pscustomobject]@{{instance_id='SUPERVISOR-DEGRADED'}};
        discovery=[pscustomobject]@{{
            state='degraded'; readiness='degraded'; peer_count=0;
            trusted_peer_count=0; trust_state='no_peers';
            backends=@([pscustomobject]@{{advertising=$false; browsing=$false; last_error='browser failed'}})
        }}
    }}
}}
& {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} start -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE' -NoTls
""")

    assert result.returncode != 0
    assert "discovery" in result.stderr.lower()


def test_start_allows_trusted_handshake_to_settle_after_initial_degraded_health(tmp_path):
    root = tmp_path / "hashi settling"
    remote = root / "remote"
    remote.mkdir(parents=True)
    _stub_fixed_lifecycle_setup(root)
    (root / "agents.json").write_text(
        json.dumps({"global": {"instance_id": "SUPERVISOR-SETTLING"}}),
        encoding="utf-8",
    )
    shutil.copyfile(
        ROOT / "remote/supervisor_identity.py", remote / "supervisor_identity.py"
    )
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
$global:HealthCalls = 0
function Start-ScheduledTask {{ param($TaskName) }}
function Start-Sleep {{ param([int]$Milliseconds) }}
function Invoke-RestMethod {{
    param($Method, $Uri, $TimeoutSec)
    $global:HealthCalls++
    $Ready = $global:HealthCalls -ge 30
    [pscustomobject]@{{
        ok=$true; status=$(if ($Ready) {{ 'ready' }} else {{ 'degraded' }});
        instance=[pscustomobject]@{{instance_id='SUPERVISOR-SETTLING'}};
        discovery=[pscustomobject]@{{
            state=$(if ($Ready) {{ 'ready' }} else {{ 'degraded' }});
            readiness=$(if ($Ready) {{ 'ready' }} else {{ 'starting' }});
            peer_count=$(if ($Ready) {{ 1 }} else {{ 0 }});
            trusted_peer_count=$(if ($Ready) {{ 1 }} else {{ 0 }});
            trust_state=$(if ($Ready) {{ 'accepted' }} else {{ 'pending' }});
            backends=@([pscustomobject]@{{advertising=$true; browsing=$true}})
        }}
    }}
}}
& {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} start -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE' -NoTls
""")

    assert result.returncode == 0, result.stderr
    assert "trusted_peer" in result.stdout


def test_doctor_uses_configured_tls_and_accepts_ready_empty(tmp_path):
    root = tmp_path / "hashi tls"
    remote = root / "remote"
    remote.mkdir(parents=True)
    (root / "agents.json").write_text(
        json.dumps(
            {
                "global": {
                    "instance_id": "SUPERVISOR-TLS",
                    "remote_port": 19002,
                }
            }
        ),
        encoding="utf-8",
    )
    (remote / "config.yaml").write_text(
        "server:\n  port: 19001\n  use_tls: true\n",
        encoding="utf-8",
    )
    shutil.copyfile(
        ROOT / "remote/supervisor_identity.py", remote / "supervisor_identity.py"
    )
    observed_uri = tmp_path / "health-uri.txt"
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
function Get-NetFirewallRule {{ @() }}
function Get-NetTCPConnection {{ @() }}
function Invoke-RestMethod {{
    param($Method, $Uri, $TimeoutSec, $ContentType, $Body)
    if ($Uri -notmatch '/lan-readiness/report') {{
        Set-Content -LiteralPath {_ps_string(observed_uri)} -Value $Uri
    }}
    [pscustomobject]@{{
        ok=$true; status='ready';
        instance=[pscustomobject]@{{instance_id='SUPERVISOR-TLS'}};
        discovery=[pscustomobject]@{{
            state='ready_empty'; readiness='ready'; peer_count=0;
            trusted_peer_count=0; trust_state='no_peers';
            backends=@([pscustomobject]@{{advertising=$true; browsing=$true}})
        }}
    }}
}}
& {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} doctor -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)}
""")

    assert result.returncode == 0, result.stderr
    assert observed_uri.read_text(encoding="utf-8-sig").strip() == "https://127.0.0.1:19002/health"
    assert "RemoteHealthMode" in result.stdout
    assert "ready_empty" in result.stdout
# HASHI-Fingerprint: hfp_fe0457bf7c984c12b12d7aa97547a06a

def test_missing_fixed_restart_task_fails_before_stopping_or_launching(tmp_path):
    root = tmp_path / "hashi manual fallback"
    remote = root / "remote"
    remote.mkdir(parents=True)
    (root / "agents.json").write_text(
        json.dumps({"global": {"instance_id": "RESTART-EXACT"}}), encoding="utf-8"
    )
    shutil.copyfile(ROOT / "remote/supervisor_identity.py", remote / "supervisor_identity.py")
    captured = tmp_path / "fallback.json"
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
function Get-ScheduledTask {{ param($TaskName, $ErrorAction) $null }}
function powershell.exe {{
    param([switch]$NoProfile, [switch]$NonInteractive, $ExecutionPolicy,
          $File, $Action, [switch]$Resume, [switch]$ApiGateway)
    @{{File=$File; Action=$Action; Resume=[bool]$Resume; ApiGateway=[bool]$ApiGateway}} |
        ConvertTo-Json | Set-Content -Encoding UTF8 -LiteralPath {_ps_string(captured)}
    $global:LASTEXITCODE = 0
}}
& {_ps_string(ROOT / 'bin/hashi_restart_ctl.ps1')} trigger -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)}
""")
    assert result.returncode != 0
    assert not captured.exists()
    assert "Missing fixed restart task" in result.stderr

def _seed_supervisor_root(root, instance_id, *, with_restart_controller=True):
    remote = root / "remote"
    remote.mkdir(parents=True, exist_ok=True)
    (root / "agents.json").write_text(
        json.dumps({"global": {"instance_id": instance_id}}),
        encoding="utf-8",
    )
    shutil.copyfile(ROOT / "remote/supervisor_identity.py", remote / "supervisor_identity.py")
    (remote / "service.py").write_text("# entrypoint\n", encoding="utf-8")
    if with_restart_controller:
        (root / "bin").mkdir(exist_ok=True)
        for filename in ("hashi_restart_ctl.ps1", "hashi_restart_task_runner.ps1", "bridge_ctl.ps1"):
            shutil.copyfile(ROOT / "bin" / filename, root / "bin" / filename)
    return root


_TASK_DOUBLES = """
$global:RegisteredTasks = @()
$global:RetiredTasks = @()
function Get-ScheduledTask { param($TaskName, $ErrorAction) }
function Stop-ScheduledTask { param($TaskName) }
function Unregister-ScheduledTask { param($TaskName, [switch]$Confirm) }
function New-ScheduledTaskAction {
    param($Execute, $Argument, $WorkingDirectory)
    [pscustomobject]@{Execute=$Execute; Arguments=$Argument; WorkingDirectory=$WorkingDirectory}
}
function New-ScheduledTaskTrigger { [pscustomobject]@{Kind='logon'} }
function New-ScheduledTaskSettingsSet { [pscustomobject]@{} }
function New-ScheduledTaskPrincipal {
    param($UserId, $LogonType, $RunLevel)
    [pscustomobject]@{UserId=$UserId; LogonType=$LogonType; RunLevel=[string]$RunLevel}
}
function New-ScheduledTask {
    param($Action, $Trigger, $Settings, $Principal)
    [pscustomobject]@{Actions=@($Action); Trigger=$Trigger; Principal=$Principal}
}
function Register-ScheduledTask {
    param($TaskName, $InputObject, [switch]$Force, $ErrorAction)
    $global:RegisteredTasks += [pscustomobject]@{
        TaskName=$TaskName
        Action=@($InputObject.Actions)[0]
        Principal=$InputObject.Principal
    }
}
"""


@pytest.mark.parametrize("had_previous", [False, True])
def test_a_rejected_account_change_never_leaves_a_bootable_registration(tmp_path, had_previous):
    # Registering as LocalService happens after New-Service created the
    # definition. If SCM rejects that change the leftover must not be able to
    # start at the next boot - least of all as the default LocalSystem account -
    # and a host that already had a working supervisor must keep it.
    root = _seed_supervisor_root(tmp_path / "hashi rejected account", "SUPERVISOR-REJECTED")
    previous_path = '"C:\\old\\python.exe" -B C:\\old\\remote\\service.py'
    previous = (
        {
            "HashiRemote-supervisor-rejected": {
                "path": previous_path,
                "startup_type": "Automatic",
                "start_mode": "Auto",
                "start_name": "NT AUTHORITY\\LocalSystem",
                "sid": "S-1-5-80-11-22-33-44-55",
            }
        }
        if had_previous
        else None
    )
    captured = tmp_path / "rejected.json"
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
{_TASK_DOUBLES}
{_scm_doubles(reject_account=True, existing=previous)}
try {{
    & {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} register -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE'
}} catch {{
    Write-Host "REGISTER-FAILED: $($_.Exception.Message)"
}}
[pscustomobject]@{{ Created=$global:NewServiceCalls; Registered=$global:Services; ScCalls=$global:ScCalls }} |
    ConvertTo-Json -Depth 8 | Set-Content -Encoding UTF8 -LiteralPath {_ps_string(captured)}
""")

    assert "REGISTER-FAILED" in result.stdout
    assert "rejected the account" in result.stdout
    state = json.loads(captured.read_text(encoding="utf-8-sig"))
    created = state["Created"]
    if isinstance(created, dict):
        created = [created]
    # The replacement never claimed boot start, and it was created disabled.
    assert created[0]["StartupType"] == "Disabled"
    if had_previous:
        # Only the restored previous definition follows, and it is the one that
        # was already working before the attempt - rebuilt disabled first, then
        # put back on its previous start mode (asserted through the SCM record
        # below), so a refused rollback cannot leave it bootable.
        assert [entry["StartupType"] for entry in created[1:]] == ["Disabled"]
        assert created[1]["PathName"] == previous_path
    else:
        assert len(created) == 1
    boot_calls = [
        index
        for index, call in enumerate(state["ScCalls"])
        if call.startswith("config ") and call.split()[-1] == "auto"
    ]
    if had_previous:
        # Exactly one boot-start switch, made by the rollback after it rebuilt
        # the definition disabled and verified its account.
        account_calls = [
            index for index, call in enumerate(state["ScCalls"]) if "obj=" in call
        ]
        assert len(boot_calls) == 1
        assert account_calls and boot_calls[0] > account_calls[-1]
    else:
        assert boot_calls == []
    registered = state["Registered"]
    if had_previous:
        # The previous working registration is back, untouched.
        restored = registered["HashiRemote-supervisor-rejected"]
        assert restored["PathName"] == previous_path
        assert restored["StartName"] == "NT AUTHORITY\\LocalSystem"
        assert restored["StartMode"] == "Auto"
    else:
        # Nothing bootable is left behind on a fresh install.
        assert registered in ({}, None)


@pytest.mark.parametrize(
    "reject_calls, restored",
    [
        # Only the replacement is refused, so the previous LocalService/Auto
        # registration has to come back exactly as it was.
        ((1,), True),
        # The account is refused during the rollback too. Whatever is left must
        # not be able to start at boot.
        ((1, 2), False),
    ],
)
def test_a_refused_rollback_never_restores_a_bootable_local_system_registration(
    tmp_path, reject_calls, restored,
):
    previous_path = '"C:\\old\\python.exe" -B C:\\old\\remote\\service.py'
    root = _seed_supervisor_root(
        tmp_path / "hashi rollback account", "SUPERVISOR-ROLLBACK"
    )
    previous = {
        "HashiRemote-supervisor-rollback": {
            "path": previous_path,
            "startup_type": "Automatic",
            "start_mode": "Auto",
            "start_name": "NT AUTHORITY\\LocalService",
            "sid": "S-1-5-80-11-22-33-44-55",
        }
    }
    captured = tmp_path / "rollback.json"
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
{_TASK_DOUBLES}
{_scm_doubles(reject_account_calls={",".join(str(call) for call in reject_calls)}, existing=previous)}
try {{
    & {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} register -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE'
}} catch {{
    Write-Host "REGISTER-FAILED: $($_.Exception.Message)"
}}
[pscustomobject]@{{ Created=$global:NewServiceCalls; Registered=$global:Services; ScCalls=$global:ScCalls }} |
    ConvertTo-Json -Depth 8 | Set-Content -Encoding UTF8 -LiteralPath {_ps_string(captured)}
""")

    assert "REGISTER-FAILED" in result.stdout, result.stdout + result.stderr
    state = json.loads(captured.read_text(encoding="utf-8-sig"))
    created = state["Created"]
    if isinstance(created, dict):
        created = [created]
    registered = state["Registered"]["HashiRemote-supervisor-rollback"]
    assert created[0]["StartupType"] == "Disabled"
    # The rollback rebuilds the previous definition disabled as well: recreating
    # it with its old start mode would install it as LocalSystem until the
    # account is applied, which is exactly the leftover this guards against.
    assert [entry["StartupType"] for entry in created[1:]] == ["Disabled"]
    assert created[1]["PathName"] == previous_path
    if restored:
        assert registered["StartName"] == "NT AUTHORITY\\LocalService"
        assert registered["StartMode"] == "Auto"
        assert any("start= auto" in call for call in state["ScCalls"])
    else:
        assert "left 'Disabled'" in result.stdout, result.stdout
        assert registered["StartMode"] == "Disabled"
        assert not any("start= auto" in call for call in state["ScCalls"])


def test_a_migrated_host_withdraws_the_shared_trigger_grant(tmp_path):
    # Hosts that ran the previous registration delegated every instance's fixed
    # tasks to the shared LocalService account, so two instances on one host
    # matched the same principal. The migration has to withdraw that ACE - and
    # nothing else: other principals keep exactly the access they had.
    root = _seed_supervisor_root(tmp_path / "hashi legacy grant", "LEGACY-GRANT")
    other_principal = "S-1-5-21-1111-2222-3333-1001"
    captured = tmp_path / "legacy-grant.json"
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
{_TASK_DOUBLES}
{_scm_doubles()}
$Legacy = 'O:BAG:SYD:(A;;FA;;;SY)(A;;FA;;;BA)(A;;0x1200A9;;;LS)(A;;0x1200A9;;;{other_principal})'
$global:TaskSecurity['HashiRestart-legacy-grant'] = $Legacy
$global:TaskSecurity['HashiRuntime-legacy-grant'] = $Legacy
# The fixed tasks keep the operator identity, exactly as Resolve-RemoteTaskPrincipal
# resolves it on a real host.
$Operator = [Security.Principal.WindowsIdentity]::GetCurrent().Name
& {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} register -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)} -TaskUserId $Operator
[pscustomobject]@{{
    Registered=$global:Services;
    TaskSecurity=$global:TaskSecurity;
    Operator=$Operator
}} |
    ConvertTo-Json -Depth 8 | Set-Content -Encoding UTF8 -LiteralPath {_ps_string(captured)}
""")

    assert result.returncode == 0, result.stderr
    state = json.loads(captured.read_text(encoding="utf-8-sig"))
    instance_sid = state["Registered"]["HashiRemote-legacy-grant"]["Sid"].lower()
    security = {
        name.lower(): descriptor.lower()
        for name, descriptor in state["TaskSecurity"].items()
    }
    for task in ("hashirestart-legacy-grant", "hashiruntime-legacy-grant"):
        descriptor = security[task]
        assert f"0x1200a9;;;{instance_sid}" in descriptor
        # The shared account SID may no longer trigger this instance's tasks.
        assert "0x1200a9;;;ls" not in descriptor
        # Everything else survives the migration untouched.
        assert "fa;;;sy" in descriptor and "fa;;;ba" in descriptor
        # One ACE withdrawn, one added: nothing else was rewritten.
        assert descriptor.count("(a;;") == 4
        assert f"0x1200a9;;;{other_principal.lower()}" in descriptor


def test_a_legacy_task_host_passes_no_trigger_principal(tmp_path):
    # A host that still runs only the retired logon task has no instance SID to
    # delegate to. Re-granting the shared account there would restore exactly
    # the widening the service migration removes, so nothing is delegated and
    # the existing task ACL is left alone.
    root = tmp_path / "hashi legacy trigger"
    remote = root / "remote"
    remote.mkdir(parents=True)
    (root / "agents.json").write_text(
        json.dumps({"global": {"instance_id": "SUPERVISOR-LEGACY-TRIGGER"}}),
        encoding="utf-8",
    )
    shutil.copyfile(
        ROOT / "remote/supervisor_identity.py", remote / "supervisor_identity.py"
    )
    (root / "bin").mkdir()
    recorded = tmp_path / "trigger-arg.txt"
    (root / "bin/hashi_restart_ctl.ps1").write_text(
        "param($Action, $HashiRoot, $CodeRoot, $Python, $TaskUserId, $TriggerUserId)" + chr(10)
        + "if ($Action -ne 'ensure') { throw 'Unexpected lifecycle operation' }" + chr(10)
        + "Set-Content -LiteralPath '" + str(recorded) + "' -Value ([string]$TriggerUserId)" + chr(10),
        encoding="utf-8",
    )

    def run(supervisor_service):
        doubles = _scm_doubles(
            existing=(
                {
                    "HashiRemote-supervisor-legacy-trigger": {
                        "path": '"C:\\old\\python.exe" -B C:\\old\\remote\\service.py',
                        "startup_type": "Automatic",
                        "start_mode": "Auto",
                        "start_name": "NT AUTHORITY\\LocalService",
                        "sid": "S-1-5-80-77-88-99-11-22",
                    }
                }
                if supervisor_service
                else None
            )
        )
        result = _powershell(f"""
$ErrorActionPreference = 'Stop'
{doubles}
function Start-ScheduledTask {{ param($TaskName) }}
function Start-Sleep {{ param([int]$Milliseconds) }}
function Invoke-RestMethod {{
    param($Method, $Uri, $TimeoutSec)
    [pscustomobject]@{{
        ok=$true; status='ready';
        instance=[pscustomobject]@{{instance_id='SUPERVISOR-LEGACY-TRIGGER'}};
        discovery=[pscustomobject]@{{
            state='ready'; readiness='ready'; peer_count=1;
            trusted_peer_count=1; trust_state='accepted';
            backends=@([pscustomobject]@{{advertising=$true; browsing=$true}})
        }}
    }}
}}
& {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} start -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE' -NoTls
""")
        assert result.returncode == 0, result.stderr
        return recorded.read_text(encoding="utf-8").strip()

    assert run(supervisor_service=False) == ""
    assert run(supervisor_service=True) == "S-1-5-80-77-88-99-11-22"

    # And the delegated-nothing path really writes nothing: an empty trigger
    # principal must leave the task ACL byte for byte as it was.
    untouched_state = tmp_path / "untouched.json"
    untouched = _powershell(f"""
$ErrorActionPreference = 'Stop'
{_TASK_DOUBLES}
$global:TaskSecurity = @{{}}
$global:TaskSecurityWrites = @()
$Preset = 'O:BAG:SYD:(A;;FA;;;SY)(A;;FA;;;BA)'
$global:TaskSecurity['HashiRestart-supervisor-legacy-trigger'] = $Preset
$global:TaskSecurity['HashiRuntime-supervisor-legacy-trigger'] = $Preset
& {_ps_string(ROOT / 'bin/hashi_restart_ctl.ps1')} register -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE' -TriggerUserId ''
[pscustomobject]@{{ TaskSecurity=$global:TaskSecurity; Writes=$global:TaskSecurityWrites.Count }} |
    ConvertTo-Json -Depth 8 | Set-Content -Encoding UTF8 -LiteralPath {_ps_string(untouched_state)}
""")
    assert untouched.returncode == 0, untouched.stderr
    observed = json.loads(untouched_state.read_text(encoding="utf-8-sig"))
    # One write per task: the operator read delegation. A trigger grant would
    # add a second write for each of them.
    assert observed["Writes"] == 2
    for descriptor in observed["TaskSecurity"].values():
        assert "0x1200a9;;;ls" not in descriptor.lower()


def test_two_instances_delegate_the_restart_to_their_own_service(tmp_path):
    # Both supervisors run as NT AUTHORITY\LocalService. Only the per-service
    # SID can express "this instance may start this instance's fixed tasks",
    # so a host that migrates two instances must not hand either one the
    # shared account SID.
    alpha_root = _seed_supervisor_root(tmp_path / "hashi alpha", "ALPHA-ONE")
    beta_root = _seed_supervisor_root(tmp_path / "hashi beta", "BETA-TWO")
    captured = tmp_path / "two-instances.json"
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
{_TASK_DOUBLES}
{_scm_doubles()}
& {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} register -HashiRoot {_ps_string(alpha_root)} -Python {_ps_string(sys.executable)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE'
& {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} register -HashiRoot {_ps_string(beta_root)} -Python {_ps_string(sys.executable)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE'
[pscustomobject]@{{ Registered=$global:Services; TaskSecurity=$global:TaskSecurity }} |
    ConvertTo-Json -Depth 8 | Set-Content -Encoding UTF8 -LiteralPath {_ps_string(captured)}
""")

    assert result.returncode == 0, result.stderr
    state = json.loads(captured.read_text(encoding="utf-8-sig"))
    registered = state["Registered"]
    alpha_sid = registered["HashiRemote-alpha-one"]["Sid"].lower()
    beta_sid = registered["HashiRemote-beta-two"]["Sid"].lower()
    assert alpha_sid != beta_sid
    assert registered["HashiRemote-alpha-one"]["StartName"] == "NT AUTHORITY\\LocalService"
    assert registered["HashiRemote-beta-two"]["StartName"] == "NT AUTHORITY\\LocalService"

    security = {name.lower(): descriptor.lower() for name, descriptor in state["TaskSecurity"].items()}
    for task, own_sid, other_sid in (
        ("hashirestart-alpha-one", alpha_sid, beta_sid),
        ("hashiruntime-alpha-one", alpha_sid, beta_sid),
        ("hashirestart-beta-two", beta_sid, alpha_sid),
        ("hashiruntime-beta-two", beta_sid, alpha_sid),
    ):
        descriptor = security[task]
        assert f"0x1200a9;;;{own_sid}" in descriptor
        assert f"0x1200a9;;;{other_sid}" not in descriptor
        # The shared account SID (S-1-5-19, SDDL alias LS) must not be able to
        # trigger any instance's fixed task.
        assert "0x1200a9;;;ls" not in descriptor


def _icacls(path):
    return subprocess.run(
        ["icacls.exe", str(path)], capture_output=True, text=True, check=True
    ).stdout


def _aces_for(text, sid):
    wanted = str(sid).lower()
    return [line for line in text.splitlines() if wanted in line.lower()]


def _enable_fixture(tmp_path, instance_id):
    root = tmp_path / "hashi enable switch"
    remote = root / "remote"
    remote.mkdir(parents=True)
    _stub_fixed_lifecycle_setup(root)
    (root / "agents.json").write_text(
        json.dumps({"global": {"instance_id": instance_id}}), encoding="utf-8"
    )
    shutil.copyfile(
        ROOT / "remote/supervisor_identity.py", remote / "supervisor_identity.py"
    )
    (remote / "service.py").write_text("# entrypoint\n", encoding="utf-8")
    return root


def test_register_scopes_runtime_writes_to_the_instance_service_sid(tmp_path):
    root = tmp_path / "hashi runtime scope"
    remote = root / "remote"
    remote.mkdir(parents=True)
    _stub_fixed_lifecycle_setup(root)
    (root / "agents.json").write_text(
        json.dumps({"global": {"instance_id": "SUPERVISOR-SCOPE"}}), encoding="utf-8"
    )
    shutil.copyfile(
        ROOT / "remote/supervisor_identity.py", remote / "supervisor_identity.py"
    )
    (remote / "service.py").write_text("# entrypoint\n", encoding="utf-8")
    (root / "state").mkdir()
    (root / "logs").mkdir()
    (root / "instances.json").write_text('{"instances": {}}\n', encoding="utf-8")

    captured = tmp_path / "scope.json"
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
{_scm_doubles()}
& {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} register -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE'
# An earlier release may have granted this SID a broader scope on the instance
# root; registering again has to replace that ACE with read+execute, not merge
# into it - ACE merging only ever widens rights.
$Sid = [string](@($global:Services.Values)[0].Sid)
if (-not $Sid) {{ throw 'the registration did not report a service SID' }}
$Old = Get-Acl -LiteralPath {_ps_string(root)}
$Old.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new(
    [System.Security.Principal.SecurityIdentifier]::new($Sid),
    [System.Security.AccessControl.FileSystemRights]::Modify,
    [System.Security.AccessControl.InheritanceFlags]"ContainerInherit, ObjectInherit",
    [System.Security.AccessControl.PropagationFlags]::None,
    [System.Security.AccessControl.AccessControlType]::Allow))
Set-Acl -LiteralPath {_ps_string(root)} -AclObject $Old
& {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} register -HashiRoot {_ps_string(root)} -Python {_ps_string(sys.executable)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE'
[pscustomobject]@{{ Registered=$global:Services }} | ConvertTo-Json -Depth 8 |
    Set-Content -Encoding UTF8 -LiteralPath {_ps_string(captured)}
""")

    assert result.returncode == 0, result.stderr
    state = json.loads(captured.read_text(encoding="utf-8-sig"))
    sid = next(iter(state["Registered"].values()))["Sid"]

    # Read + execute on the instance home, so the supervisor can import its code,
    # read its configuration and start its interpreter.
    home = _aces_for(_icacls(root), sid)
    assert len(home) == 1, home
    assert "(RX)" in home[0] and "(M)" not in home[0] and "(F)" not in home[0], home[0]

    # Write only where the supervisor actually writes, and only there. A second
    # registration must replace this ACE, never stack a duplicate one.
    for writable in (root / "state", root / "logs"):
        text = _icacls(writable)
        explicit = [line for line in _aces_for(text, sid) if "(I)" not in line]
        assert len(explicit) == 1, (writable, explicit)
        assert "(OI)(CI)(M)" in explicit[0], (writable, explicit[0])
        assert "NT AUTHORITY\\LOCAL SERVICE" not in text

    # The instance root stays read-only for the service identity: FILE_DELETE_CHILD
    # there would let peer terminal commands delete agents.json or config.yaml.
    view = _aces_for(_icacls(root / "instances.json"), sid)
    assert [line for line in view if "(I)" not in line] == [], view
    assert all("(I)(RX)" in line for line in view), view


@pytest.mark.parametrize("action", ["register", "install", "enable"])
def test_migration_retires_the_logon_task_only_after_the_service_passes_acceptance(
    tmp_path, service_readable_python, action,
):
    root = _enable_fixture(tmp_path, "SUPERVISOR-ENABLE")
    interpreter = service_readable_python
    if action == "register":
        # The instance SID grant alone must also pass preflight.
        subprocess.run(
            ["icacls.exe", str(root), "/inheritance:r", "/grant:r", f"*{_current_sid()}:(OI)(CI)(F)"],
            capture_output=True, text=True, check=True,
        )
        runtime = root / "runtime"
        shutil.copytree(service_readable_python.parent, runtime)
        interpreter = runtime / "python.exe"
    captured = tmp_path / "enable.json"
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
$global:Events = @()
{_scm_doubles()}
function Get-ScheduledTask {{
    param($TaskName, $ErrorAction)
    if ($TaskName -eq 'HashiRemote-supervisor-enable') {{
        [pscustomobject]@{{
            TaskName=$TaskName
            State='Ready'
            Actions=@([pscustomobject]@{{WorkingDirectory={_ps_string(root)}}})
            Principal=[pscustomobject]@{{UserId='CONTRACT\\operator'}}
        }}
    }}
}}
function Stop-ScheduledTask {{ param($TaskName) $global:Events += 'stop-task' }}
function Start-ScheduledTask {{ param($TaskName) $global:Events += 'start-task' }}
function Unregister-ScheduledTask {{ param($TaskName, [switch]$Confirm) $global:Events += 'unregister-task' }}
function Start-Sleep {{ param([int]$Milliseconds) }}
function Start-Service {{ param($Name) $global:Events += 'start-service' }}
function Invoke-RestMethod {{
    param($Method, $Uri, $TimeoutSec)
    $global:Events += "health:$($global:Services['HashiRemote-supervisor-enable'].StartMode)"
    [pscustomobject]@{{
        ok=$true; status='ready';
        instance=[pscustomobject]@{{instance_id='SUPERVISOR-ENABLE'}};
        discovery=[pscustomobject]@{{
            state='ready_empty'; readiness='ready'; peer_count=0;
            trusted_peer_count=0; trust_state='no_peers';
            backends=@([pscustomobject]@{{advertising=$true; browsing=$true}})
        }}
    }}
}}
& {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} {action} -HashiRoot {_ps_string(root)} -Python {_ps_string(interpreter)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE' -NoTls -Port 18999
[pscustomobject]@{{ Events=$global:Events; Registered=$global:Services }} | ConvertTo-Json -Depth 8 |
    Set-Content -Encoding UTF8 -LiteralPath {_ps_string(captured)}
""")

    assert result.returncode == 0, result.stderr
    state = json.loads(captured.read_text(encoding="utf-8-sig"))
    events = state["Events"]
    assert "unregister-task" in events
    assert events.index("stop-task") < events.index("start-service")
    assert events.index("start-service") < events.index("health:Manual")
    # Retirement comes last: the logon task survives until /health accepted the
    # service, so a failed switch still has a supervisor to fall back on.
    assert events.index("health:Manual") < events.index("unregister-task")
    assert next(iter(state["Registered"].values()))["StartMode"] == "Auto"


def test_enable_restores_the_logon_supervisor_when_the_service_fails_acceptance(
    tmp_path, service_readable_python,
):
    root = _enable_fixture(tmp_path, "SUPERVISOR-REFUSED")
    captured = tmp_path / "enable-failed.json"
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
$global:Events = @()
{_scm_doubles()}
function Get-ScheduledTask {{
    param($TaskName, $ErrorAction)
    if ($TaskName -eq 'HashiRemote-supervisor-refused') {{
        [pscustomobject]@{{
            TaskName=$TaskName
            State='Ready'
            Actions=@([pscustomobject]@{{WorkingDirectory={_ps_string(root)}}})
            Principal=[pscustomobject]@{{UserId='CONTRACT\\operator'}}
        }}
    }}
}}
function Stop-ScheduledTask {{ param($TaskName) $global:Events += 'stop-task' }}
function Start-ScheduledTask {{ param($TaskName) $global:Events += 'start-task' }}
function Unregister-ScheduledTask {{ param($TaskName, [switch]$Confirm) $global:Events += 'unregister-task' }}
function Start-Sleep {{ param([int]$Milliseconds) }}
function Start-Service {{ param($Name) $global:Events += 'start-service' }}
function Invoke-RestMethod {{ param($Method, $Uri, $TimeoutSec) throw 'connection refused' }}
$Failure = ''
try {{
    & {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} enable -HashiRoot {_ps_string(root)} -Python {_ps_string(service_readable_python)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE' -NoTls -Port 18999
}} catch {{
    $Failure = $_.Exception.Message
}}
[pscustomobject]@{{ Failure=$Failure; Events=$global:Events; Registered=$global:Services }} |
    ConvertTo-Json -Depth 8 | Set-Content -Encoding UTF8 -LiteralPath {_ps_string(captured)}
if ($Failure) {{ exit 3 }}
""")

    assert result.returncode == 3, (result.returncode, result.stderr)
    state = json.loads(captured.read_text(encoding="utf-8-sig"))
    events = state["Events"]
    assert "failed acceptance" in state["Failure"]
    # The definition that refused acceptance must not be retired into a boot
    # start, and the previous supervisor has to come back.
    assert "unregister-task" not in events
    assert "start-task" in events
    assert events.index("start-task") > events.index("start-service")
    assert next(iter(state["Registered"].values()))["StartMode"] == "Manual"


def _current_sid():
    return subprocess.run(
        ["whoami.exe", "/user", "/fo", "csv", "/nh"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip().split(",")[-1].strip().strip('"')


@pytest.fixture(scope="session")
def service_readable_python(tmp_path_factory):
    """A runtime the installed service identity can actually read.

    The interpreter running these tests sits in a user-private virtual
    environment whose base runtime only that user, Administrators and SYSTEM may
    read - the MSI shape a switch has to refuse. A copy that grants LocalService
    read + execute stands in for the machine-wide runtime an operator would point
    the service at.
    """
    target = tmp_path_factory.mktemp("service-runtime") / "python"
    shutil.copytree(Path(sys.base_prefix), target)
    subprocess.run(
        ["icacls.exe", str(target), "/grant", "*S-1-5-19:(OI)(CI)(RX)"],
        capture_output=True,
        text=True,
        check=True,
    )
    return target / "python.exe"


def _switch_harness(root, *, instance_id, principal, health):
    """PowerShell doubles for the migration switch, with a chosen health result."""
    if health == "ready":
        health_block = """
function Invoke-RestMethod {
    param($Method, $Uri, $TimeoutSec)
    $global:Events += 'health'
    [pscustomobject]@{
        ok=$true; status='ready';
        instance=[pscustomobject]@{instance_id='__INSTANCE__'};
        discovery=[pscustomobject]@{
            state='ready_empty'; readiness='ready'; peer_count=0;
            trusted_peer_count=0; trust_state='no_peers';
            backends=@([pscustomobject]@{advertising=$true; browsing=$true})
        }
    }
}
""".replace("__INSTANCE__", instance_id)
    else:
        health_block = """
function Invoke-RestMethod {
    param($Method, $Uri, $TimeoutSec)
    $global:Events += 'health'
    throw 'connection refused'
}
"""
    task = f"HashiRemote-{instance_id.lower()}"
    return f"""
$ErrorActionPreference = 'Stop'
$global:Events = @()
{_scm_doubles()}
function Get-ScheduledTask {{
    param($TaskName, $ErrorAction)
    if ($TaskName -eq '{task}') {{
        [pscustomobject]@{{
            TaskName=$TaskName
            State='Ready'
            Actions=@([pscustomobject]@{{WorkingDirectory={_ps_string(root)}}})
            Principal=[pscustomobject]@{{UserId={_ps_string(principal)}}}
        }}
    }}
}}
function Stop-ScheduledTask {{ param($TaskName) $global:Events += 'stop-task' }}
function Start-ScheduledTask {{ param($TaskName) $global:Events += 'start-task' }}
function Unregister-ScheduledTask {{ param($TaskName, [switch]$Confirm) $global:Events += 'unregister-task' }}
function Start-Sleep {{ param([int]$Milliseconds) }}
function Start-Service {{ param($Name) $global:Events += 'start-service' }}
{health_block}
"""


def _seed_credential(root, *extra_sids):
    secrets = root / "secrets.json"
    secrets.write_text('{"hashi_remote_shared_token":"test-only"}\n', encoding="utf-8")
    subprocess.run(
        ["icacls.exe", str(secrets), "/inheritance:r", "/grant:r", f"*{_current_sid()}:(F)"],
        capture_output=True,
        text=True,
        check=True,
    )
    for sid in extra_sids:
        subprocess.run(
            ["icacls.exe", str(secrets), "/grant", f"*{sid}:(F)"],
            capture_output=True,
            text=True,
            check=True,
        )
    return secrets


def _running_remote_service(name):
    return {
        name: {
            "path": r'"C:\old\python.exe" -B C:\old\remote\service.py',
            "startup_type": "Automatic",
            "start_mode": "Auto",
            "start_name": r"NT AUTHORITY\LocalService",
            "status": "Running",
        }
    }


@pytest.mark.parametrize(
    ("action", "denied", "running_service"),
    [
        ("enable", False, False), ("register", False, False),
        ("install", False, False), ("enable", True, False),
        ("enable", False, True), ("register", False, True), ("install", False, True),
    ],
)
def test_migration_refuses_an_unusable_interpreter(
    tmp_path, service_readable_python, action, denied, running_service,
):
    root = _enable_fixture(tmp_path, "SUPERVISOR-NOPY")
    secrets = _seed_credential(root, "S-1-5-20")
    previous_acl = _icacls(secrets)
    # Check both a private base runtime and an explicit deny overriding a group
    # grant on the launcher. The latter used to pass the allow-only preflight.
    base_python = service_readable_python
    if not denied:
        private_runtime = tmp_path / "private runtime"
        shutil.copytree(service_readable_python.parent, private_runtime)
        subprocess.run(
            [
                "icacls.exe", str(private_runtime), "/inheritance:r",
                "/grant:r", f"*{_current_sid()}:(OI)(CI)(F)",
            ],
            capture_output=True, text=True, check=True,
        )
        base_python = private_runtime / "python.exe"
    private_venv = tmp_path / "operator private" / "venv"
    subprocess.run(
        [str(base_python), "-m", "venv", "--without-pip", str(private_venv)],
        capture_output=True,
        text=True,
        check=True,
    )
    interpreter = private_venv / "Scripts" / "python.exe"
    assert interpreter.exists()
    if denied:
        subprocess.run(
            ["icacls.exe", str(private_venv), "/grant", "*S-1-1-0:(OI)(CI)(RX)"],
            capture_output=True, text=True, check=True,
        )
        subprocess.run(
            ["icacls.exe", str(interpreter), "/deny", "*S-1-5-19:(RX)"],
            capture_output=True, text=True, check=True,
        )
    captured = tmp_path / "enable-nopy.json"
    name = "HashiRemote-supervisor-nopy"
    previous = _running_remote_service(name) if running_service else None
    harness = (
        _scm_doubles(existing=previous)
        + "\nfunction Invoke-RestMethod { throw 'Health must not be requested before preflight' }\n"
        if running_service
        else _switch_harness(
            root, instance_id="SUPERVISOR-NOPY",
            principal=r"NT AUTHORITY\NETWORK SERVICE", health="ready",
        )
    )
    result = _powershell(f"""
{harness}
$Failure = ''
try {{
    & {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} {action} -HashiRoot {_ps_string(root)} -Python {_ps_string(interpreter)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE' -NoTls -Port 18999
}} catch {{
    $Failure = $_.Exception.Message
}}
[pscustomobject]@{{
    Failure=$Failure; Events=$global:Events; Registered=$global:Services
    Created=$global:NewServiceCalls; ServiceEvents=$global:ServiceEvents
}} |
    ConvertTo-Json -Depth 8 | Set-Content -Encoding UTF8 -LiteralPath {_ps_string(captured)}
if ($Failure) {{ exit 3 }}
""")

    assert result.returncode == 3, (result.returncode, result.stderr)
    state = json.loads(captured.read_text(encoding="utf-8-sig"))
    failure = state["Failure"]
    assert "cannot read the interpreter" in failure, failure
    inaccessible = str(interpreter if denied else base_python.parent)
    assert inaccessible.lower() in failure.lower(), failure
    # Nothing was switched: the supervisor that still works kept running and no
    # half-installed definition is left bootable.
    assert not state["Events"], state["Events"]
    if running_service:
        assert state["ServiceEvents"] == []
        assert state["Created"] == []
        restored = state["Registered"][name]
        assert restored["PathName"] == previous[name]["path"]
        assert restored["StartMode"] == "Auto"
        assert restored["Status"] == "Running"
    else:
        assert not state["Registered"], state["Registered"]
    assert _icacls(secrets) == previous_acl


@pytest.mark.parametrize("rejected_at", ["account", "health"])
def test_refused_upgrade_restores_a_running_service(tmp_path, service_readable_python, rejected_at):
    root = _enable_fixture(tmp_path, "SUPERVISOR-RUNNING")
    name = "HashiRemote-supervisor-running"
    previous = _running_remote_service(name)
    captured = tmp_path / "running-rollback.json"
    rejected_calls = (1,) if rejected_at == "account" else ()
    result = _powershell(f"""
$ErrorActionPreference = 'Stop'
{_scm_doubles(existing=previous, reject_account_calls=rejected_calls)}
function Invoke-RestMethod {{ throw 'candidate health refused' }}
$Failure = ''
try {{
    & {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} enable -HashiRoot {_ps_string(root)} -Python {_ps_string(service_readable_python)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE' -NoTls -Port 18999
}} catch {{
    $Failure = $_.Exception.Message
}}
[pscustomobject]@{{ Failure=$Failure; Registered=$global:Services; Events=$global:ServiceEvents }} |
    ConvertTo-Json -Depth 8 | Set-Content -Encoding UTF8 -LiteralPath {_ps_string(captured)}
if ($Failure) {{ exit 3 }}
""")

    assert result.returncode == 3, (result.returncode, result.stderr)
    state = json.loads(captured.read_text(encoding="utf-8-sig"))
    reason = "rejected the account" if rejected_at == "account" else "candidate health refused"
    assert reason in state["Failure"], state["Failure"]
    restored = state["Registered"][name]
    assert restored["PathName"] == previous[name]["path"]
    assert restored["StartName"] == previous[name]["start_name"]
    assert restored["StartMode"] == previous[name]["start_mode"]
    assert restored["Status"] == "Running"
    assert state["Events"][-1] == f"start:{name}"
    assert "running in SCM" in state["Failure"]


def test_a_refused_switch_keeps_the_previous_supervisor_credential_access(
    tmp_path, service_readable_python,
):
    root = _enable_fixture(tmp_path, "SUPERVISOR-FALLBACK")
    # Before the migration the logon task's own principal reads the credential.
    secrets = _seed_credential(root, "S-1-5-20")
    assert _aces_for(_icacls(secrets), "NETWORK SERVICE")
    captured = tmp_path / "enable-fallback.json"
    result = _powershell(f"""
{_switch_harness(root, instance_id='SUPERVISOR-FALLBACK', principal='NT AUTHORITY\\NETWORK SERVICE', health='refused')}
$Failure = ''
try {{
    & {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} enable -HashiRoot {_ps_string(root)} -Python {_ps_string(service_readable_python)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE' -NoTls -Port 18999
}} catch {{
    $Failure = $_.Exception.Message
}}
[pscustomobject]@{{ Failure=$Failure; Events=$global:Events; Registered=$global:Services }} |
    ConvertTo-Json -Depth 8 | Set-Content -Encoding UTF8 -LiteralPath {_ps_string(captured)}
if ($Failure) {{ exit 3 }}
""")

    assert result.returncode == 3, (result.returncode, result.stderr)
    state = json.loads(captured.read_text(encoding="utf-8-sig"))
    events = state["Events"]
    assert "failed acceptance" in state["Failure"]
    # The fallback is only claimed once it answered /health itself.
    assert "did not answer /health" in state["Failure"], state["Failure"]
    assert "start-task" in events and "unregister-task" not in events, events
    # Restarting the task is worthless if its principal lost the credential the
    # task needs: the grant the pre-migration host had must survive the switch.
    after = _icacls(secrets)
    assert _aces_for(after, "NETWORK SERVICE"), after


def test_a_completed_switch_withdraws_the_fallback_credential_grant(
    tmp_path, service_readable_python,
):
    root = _enable_fixture(tmp_path, "SUPERVISOR-WITHDRAW")
    secrets = _seed_credential(root, "S-1-5-20")
    captured = tmp_path / "enable-withdraw.json"
    result = _powershell(f"""
{_switch_harness(root, instance_id='SUPERVISOR-WITHDRAW', principal='NT AUTHORITY\\NETWORK SERVICE', health='ready')}
& {_ps_string(ROOT / 'bin/hashi_remote_ctl.ps1')} enable -HashiRoot {_ps_string(root)} -Python {_ps_string(service_readable_python)} -TaskUserId 'NT AUTHORITY\\LOCAL SERVICE' -NoTls -Port 18999
[pscustomobject]@{{ Events=$global:Events; Registered=$global:Services }} |
    ConvertTo-Json -Depth 8 | Set-Content -Encoding UTF8 -LiteralPath {_ps_string(captured)}
""")

    assert result.returncode == 0, result.stderr
    state = json.loads(captured.read_text(encoding="utf-8-sig"))
    assert "unregister-task" in state["Events"], state["Events"]
    sid = next(iter(state["Registered"].values()))["Sid"]
    after = _icacls(secrets)
    # The retired task's principal no longer needs the credential; the service
    # SID keeps it, so the instance stays the only runtime reader.
    assert not _aces_for(after, "NETWORK SERVICE"), after
    assert _aces_for(after, sid), after


def test_legacy_remote_task_relaunches_after_core_change(tmp_path):
    remote = tmp_path / "remote"
    remote.mkdir()
    (remote / "__init__.py").write_text("", encoding="utf-8")
    (remote / "__main__.py").write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "runs = Path('runs.txt')\n"
        "code = 43 if runs.exists() else 75\n"
        "with runs.open('a', encoding='utf-8') as stream:\n"
        "    stream.write(str(os.getpid()) + '\\n')\n"
        "sys.exit(code)\n",
        encoding="utf-8",
    )
    result = _powershell(f"""
& {_ps_string(ROOT / 'bin/hashi_remote_task_runner.ps1')} -Python {_ps_string(sys.executable)} -HashiRoot {_ps_string(tmp_path)} -CodeRoot {_ps_string(tmp_path)} -LogPath {_ps_string(tmp_path / 'remote.log')} -PythonArgs '-m remote --supervised'
exit $LASTEXITCODE
""")
    assert result.returncode == 43, result.stderr
    first, second = (tmp_path / "runs.txt").read_text(encoding="utf-8").splitlines()
    assert first != second


def test_the_launcher_loads_remote_from_the_code_root_not_the_instance(tmp_path):
    # The launcher runs from HashiRoot so instance data stays put, but both roots
    # can hold a `remote` package: the code root must win, otherwise a replacement
    # keeps serving the old code out of the instance directory.
    hash_root = tmp_path / "instance"
    code_root = tmp_path / "code"
    (hash_root / "remote").mkdir(parents=True)
    (code_root / "remote").mkdir(parents=True)
    for root, marker in ((hash_root, "instance"), (code_root, "code")):
        (root / "remote" / "__init__.py").write_text("", encoding="utf-8")
        (root / "remote" / "__main__.py").write_text(
            "import os, sys\n"
            "from pathlib import Path\n"
            "runs = Path('runs.txt')\n"
            "code = 43 if runs.exists() else 75\n"
            "with runs.open('a', encoding='utf-8') as stream:\n"
            f"    stream.write('{marker}:' + str(os.getpid()) + '\\n')\n"
            "sys.exit(code)\n",
            encoding="utf-8",
        )
    result = _powershell(f"""
& {_ps_string(ROOT / 'bin/hashi_remote_task_runner.ps1')} -Python {_ps_string(sys.executable)} -HashiRoot {_ps_string(hash_root)} -CodeRoot {_ps_string(code_root)} -LogPath {_ps_string(tmp_path / 'remote.log')} -PythonArgs '-m remote --supervised'
exit $LASTEXITCODE
""")
    assert result.returncode == 43, result.stderr
    # The restart evidence lands next to the instance data, not the code root.
    runs = (hash_root / "runs.txt").read_text(encoding="utf-8").split()
    assert len(runs) == 2, runs
    assert [line.split(":")[0] for line in runs] == ["code", "code"], runs
    assert runs[0].split(":")[1] != runs[1].split(":")[1], runs
