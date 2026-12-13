param(
    [string]$BridgeHome = (Split-Path -Parent $PSScriptRoot),
    [string]$CodeRoot = "",
    [string]$PythonwExe = "",
    [string]$BindHost = "auto",
    [string]$AdvertiseHost = "",
    [string]$BrowserEndpoint = "",
    [string]$BrowserAuthFile = "",
    [string]$BrowserId = "",
    [string]$BrowserName = "",
    [string]$LogDir = "",
    [switch]$ComputerOnly,
    [switch]$BrowserOnly,
    [switch]$NoStart
)

$ErrorActionPreference = "Stop"

function Resolve-FileSystemPath {
    param([Parameter(Mandatory = $true)][string]$Path)

    $Resolved = Resolve-Path -LiteralPath $Path
    if ($Resolved.Provider.Name -ne "FileSystem") {
        throw "Path is not on the FileSystem provider: $Path"
    }
    return $Resolved.ProviderPath
}

$BridgeHome = Resolve-FileSystemPath $BridgeHome
$CodeRoot = if ([string]::IsNullOrWhiteSpace($CodeRoot)) {
    $BridgeHome
}
else {
    Resolve-FileSystemPath $CodeRoot
}
$ConfigPath = Join-Path $BridgeHome "agents.json"
if (-not (Test-Path -LiteralPath $ConfigPath -PathType Leaf)) {
    throw "HASHI configuration not found: $ConfigPath"
}

$Config = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
$InstanceId = [string]$Config.global.instance_id
if ([string]::IsNullOrWhiteSpace($InstanceId)) {
    throw "global.instance_id is required in $ConfigPath"
}
$InstanceId = $InstanceId.ToUpperInvariant()

if ([string]::IsNullOrWhiteSpace($LogDir)) {
    $LogDir = Join-Path $env:LOCALAPPDATA "HASHI\device_control\$InstanceId\logs"
}

if (-not $PythonwExe) {
    $PythonwExe = Join-Path $BridgeHome ".venv\Scripts\pythonw.exe"
}
if (-not (Test-Path -LiteralPath $PythonwExe -PathType Leaf)) {
    throw "Windowless Python executable not found: $PythonwExe"
}
$PythonwExe = (Resolve-Path -LiteralPath $PythonwExe).Path

if ($ComputerOnly -and $BrowserOnly) {
    throw "Choose at most one of -ComputerOnly or -BrowserOnly"
}
if ([string]::IsNullOrWhiteSpace($BindHost)) {
    throw "BindHost must not be empty"
}
if (-not $AdvertiseHost) {
    if ($BindHost -in @("0.0.0.0", "::")) {
        throw "AdvertiseHost is required when BindHost is a wildcard"
    }
    $AdvertiseHost = $BindHost
}

function Quote-TaskArgument {
    param([string]$Value)
    return '"' + $Value.Replace('"', '\"') + '"'
}

function Test-InteractiveTaskUser {
    param([string]$Name)
    if ([string]::IsNullOrWhiteSpace($Name)) { return $false }
    $Candidate = $Name.Trim()
    # SYSTEM, the service accounts and machine accounts never own a desktop session.
    if ($Candidate -match '^(nt authority|nt service|builtin|window manager)\\+') { return $false }
    if ($Candidate -match '\\+$') { return $false }
    if ($Candidate -match '\$$') { return $false }
    return $true
}

function Test-InteractiveLauncherSession {
    param(
        [int]$SessionId = -1,
        [bool]$Interactive = [Environment]::UserInteractive
    )
    # Session 0 hosts services and never owns a desktop, so only a higher session counts.
    # A non-interactive process cannot own a desktop either, even inside a user session, so
    # both facts have to agree before the launching identity is trusted.
    return ($SessionId -gt 0 -and $Interactive)
}

function Get-LauncherSessionId {
    try { return [int]([System.Diagnostics.Process]::GetCurrentProcess().SessionId) }
    catch { return 0 }
}

function Resolve-InteractiveTaskUser {
    param(
        [string]$CurrentUser,
        [string]$ConsoleUser,
        [string[]]$DesktopOwners = @(),
        [int]$LauncherSessionId = -1,
        [bool]$LauncherInteractive = [Environment]::UserInteractive
    )
    # An elevated or SYSTEM install reports the wrong identity, so prefer the user who
    # actually owns the interactive desktop over whatever launched this script. A service
    # account can carry an ordinary domain user name while running in Session 0, so the
    # launching identity only counts inside an interactive session.
    $Candidates = @(@($ConsoleUser) + @($DesktopOwners))
    if (Test-InteractiveLauncherSession -SessionId $LauncherSessionId -Interactive $LauncherInteractive) {
        $Candidates += @($CurrentUser)
    }
    foreach ($Candidate in $Candidates) {
        if (Test-InteractiveTaskUser $Candidate) { return $Candidate.Trim() }
    }
    throw (("No interactive desktop user could be resolved (current='{0}', console='{1}', session={2}). " -f $CurrentUser, $ConsoleUser, $LauncherSessionId) +
        "Run this installer from the signed-in user's session instead of SYSTEM, Session 0 or a service context.")
}

$CurrentUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$ConsoleUser = $null
try {
    $ConsoleUser = [string](Get-CimInstance -ClassName Win32_ComputerSystem -ErrorAction Stop).UserName
}
catch { $ConsoleUser = $null }
$DesktopOwners = @()
try {
    $DesktopOwners = @(Get-CimInstance -ClassName Win32_Process -Filter "Name='explorer.exe'" -ErrorAction Stop | ForEach-Object {
        $Owner = Invoke-CimMethod -InputObject $_ -MethodName GetOwner -ErrorAction Stop
        if ($Owner -and $Owner.User) {
            if ($Owner.Domain) { "$($Owner.Domain)\$($Owner.User)" } else { [string]$Owner.User }
        }
    } | Where-Object { $_ })
}
catch { $DesktopOwners = @() }
$TaskUser = Resolve-InteractiveTaskUser -CurrentUser $CurrentUser -ConsoleUser $ConsoleUser -DesktopOwners $DesktopOwners -LauncherSessionId (Get-LauncherSessionId)
if ($TaskUser -ne $CurrentUser) {
    Write-Host "Installing $Kind worker for interactive user $TaskUser (this shell is $CurrentUser)."
}
# The log directory above belongs to the launching account, so a task bound to another
# desktop user keeps the Worker default inside its own profile. An explicit -LogDir wins.
$LogDirExplicit = $PSBoundParameters.ContainsKey("LogDir") -and -not [string]::IsNullOrWhiteSpace($LogDir)
$TaskUserUsesLogDir = $LogDirExplicit -or ($TaskUser -eq $CurrentUser)
$TaskPrefix = "HASHI-$InstanceId-DeviceControl"

function Install-CapabilityTask {
    param(
        [Parameter(Mandatory = $true)][string]$Kind,
        [Parameter(Mandatory = $true)][string]$TaskSuffix
    )

    $Arguments = @(
        "-B",
        "-m",
        "tools.device_control_worker",
        "--kind", $Kind,
        "--bridge-home", $BridgeHome,
        "--instance-id", $InstanceId,
        "--host", $BindHost,
        "--advertise-host", $AdvertiseHost
    )
    if ($TaskUserUsesLogDir) { $Arguments += @("--log-dir", $LogDir) }
    if ($Kind -eq "browser_control") {
        if ($BrowserEndpoint) {
            $Arguments += @("--browser-endpoint", $BrowserEndpoint)
        }
        if ($BrowserAuthFile) {
            $Arguments += @("--browser-auth-file", $BrowserAuthFile)
        }
        if ($BrowserId) {
            $Arguments += @("--browser-id", $BrowserId)
        }
        if ($BrowserName) {
            $Arguments += @("--browser-name", $BrowserName)
        }
    }
    $ArgumentLine = ($Arguments | ForEach-Object { Quote-TaskArgument ([string]$_) }) -join " "
    $Action = New-ScheduledTaskAction `
        -Execute $PythonwExe `
        -Argument $ArgumentLine `
        -WorkingDirectory $CodeRoot
    # Logon start plus a periodic top-up: a worker that exited without a failure code is
    # relaunched within the repetition interval, while -MultipleInstances IgnoreNew keeps
    # exactly one instance running.
    $Trigger = @(
        (New-ScheduledTaskTrigger -AtLogOn -User $TaskUser)
        (New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
            -RepetitionInterval (New-TimeSpan -Minutes 5) `
            -RepetitionDuration (New-TimeSpan -Days 3650))
    )
    $Principal = New-ScheduledTaskPrincipal `
        -UserId $TaskUser `
        -LogonType Interactive `
        -RunLevel Limited
    $Settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -MultipleInstances IgnoreNew `
        -RestartCount 3 `
        -RestartInterval (New-TimeSpan -Minutes 1)
    $TaskName = "$TaskPrefix-$TaskSuffix"
    $ExistingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -ne $ExistingTask) {
        # Re-running the installer must also repair a worker an earlier elevated install
        # bound to SYSTEM instead of leaving that identity in place.
        $ExistingUser = [string]$ExistingTask.Principal.UserId
        if ($ExistingUser -and ($ExistingUser -ne $TaskUser)) {
            Write-Host ("Repairing {0}: registered user '{1}' -> '{2}'." -f $TaskName, $ExistingUser, $TaskUser)
        }
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    }
    Register-ScheduledTask `
        -TaskName $TaskName `
        -Action $Action `
        -Trigger $Trigger `
        -Principal $Principal `
        -Settings $Settings `
        -Description "Persistent authenticated HASHI $Kind worker for $InstanceId" `
        -Force | Out-Null
    if (-not $NoStart) {
        Start-ScheduledTask -TaskName $TaskName
    }
    Write-Host "Installed $TaskName"
}

if (-not $BrowserOnly) {
    Install-CapabilityTask -Kind "computer_control" -TaskSuffix "Computer"
}
if (-not $ComputerOnly) {
    $BrowserSuffix = if ($BrowserId) {
        "Browser-" + ($BrowserId -replace "[^a-zA-Z0-9_-]", "_")
    } else { "Browser" }
    Install-CapabilityTask -Kind "browser_control" -TaskSuffix $BrowserSuffix
}

Write-Host "Device Control Workers installed for $InstanceId using pythonw.exe."
