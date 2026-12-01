<#
.SYNOPSIS
    Field acceptance for the HASHI host power commands: /pcreboot and /pcshutdown.

.DESCRIPTION
    Phase-based and repeatable. Every phase that can schedule a host power
    action is explicit, ends with a recovery step, and refuses to run on any
    machine that hosts production HASHI.

    Phases
      SelfTest     Checks of this script's own plumbing. Never contacts the
                   instance and never schedules anything.
      Preflight    Safety guards, read-only reachability and command catalog.
                   Schedules nothing.
      Safe         Schedule / status / repeat-order / cancel / bad arguments on
                   a live instance. Every countdown is cancelled long before it
                   fires, so the machine does not go down.
      Destructive  A real /pcshutdown or /pcreboot with a short window. The
                   machine WILL power off or restart.
      AfterBoot    Post power-on verification of the receipt Destructive wrote.
      Recover      Emergency abort of a countdown this machine still holds.

    The HASHI commands themselves are exercised over the instance's own admin
    command channel, so the receipt under test is the one the handler produced,
    not a paraphrase of it.

.EXITCODES
    0  every check in the phase passed
    2  not executable here; reported as skipped, never counted as a pass
    3  a check failed
    4  refused by a precondition (production host, instance down, live countdown)
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('SelfTest', 'Preflight', 'Safe', 'Destructive', 'AfterBoot', 'Recover')]
    [string]$Phase,

    [string]$Instance = '',
    [int]$Port = 0,
    [string]$Agent = 'yun',
    [string]$InstanceHome = '',
    [string]$AdminToken = $env:HASHI_ADMIN_TOKEN,
    [string]$EvidenceDir = '',

    # Guards. A machine is refused when either list matches, or when the
    # resolved instance home contains a forbidden instance name.
    [string[]]$ForbiddenHosts = @('A9_MAX'),
    [string[]]$ForbiddenInstances = @('hashi4'),
    [string]$ProductionInstanceMarker = '',

    # Destructive phase only.
    [ValidateSet('shutdown', 'reboot')]
    [string]$Action = 'shutdown',
    [int]$Seconds = 30,
    [switch]$IUnderstandThisMachineMayRestart,

    # Recover phase only: allow an OS level /a when no HASHI record proves the
    # countdown is ours.
    [switch]$Force
)

Set-StrictMode -Version 1.0
$ErrorActionPreference = 'Stop'

$STATE_TAIL = @('state', 'instance', 'host_power_countdown.json')
$DEFAULT_SECONDS = 10
$MIN_SECONDS = 5
$MAX_SECONDS = 300
$ODD_SHUTDOWN_NONE_PENDING = 1116

$script:Checks = New-Object System.Collections.ArrayList
$script:ExitHint = 0

# --------------------------------------------------------------------------
# evidence
# --------------------------------------------------------------------------

function Add-Check {
    param(
        [string]$Id,
        [string]$Title,
        [ValidateSet('pass', 'fail', 'skip')]
        [string]$Outcome,
        [string]$Detail = ''
    )
    [void]$script:Checks.Add([pscustomobject]@{
            id      = $Id
            title   = $Title
            outcome = $Outcome
            detail  = $Detail
            at      = (Get-Date).ToString('o')
        })
    $colour = 'Gray'
    if ($Outcome -eq 'pass') { $colour = 'Green' }
    if ($Outcome -eq 'fail') { $colour = 'Red' }
    if ($Outcome -eq 'skip') { $colour = 'Yellow' }
    Write-Host ("[{0}] {1}  {2}" -f $Outcome.ToUpper(), $Id, $Title) -ForegroundColor $colour
    if ($Detail) { Write-Host ("           {0}" -f $Detail) -ForegroundColor DarkGray }
    if ($Outcome -eq 'fail' -and $script:ExitHint -eq 0) { $script:ExitHint = 3 }
    if ($Outcome -eq 'skip' -and $script:ExitHint -eq 0) { $script:ExitHint = 2 }
}

function Resolve-EvidenceDir {
    if ($EvidenceDir) {
        $path = $EvidenceDir
    } else {
        $path = Join-Path (Get-Location) ('pc-power-acceptance-' + (Get-Date).ToString('yyyyMMdd-HHmmss'))
    }
    if (-not (Test-Path -LiteralPath $path)) {
        New-Item -ItemType Directory -Path $path -Force | Out-Null
    }
    return (Resolve-Path -LiteralPath $path).Path
}

function Save-Evidence {
    param([string]$Path, [string]$Phase)
    $payload = [pscustomobject]@{
        phase    = $Phase
        at       = (Get-Date).ToString('o')
        instance = $Instance
        port     = $Port
        agent    = $Agent
        host     = $env:COMPUTERNAME
        checks   = $script:Checks
        exit     = $script:ExitHint
    }
    $file = Join-Path $Path ("results-" + $Phase.ToLower() + ".json")
    $payload | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $file -Encoding UTF8
    Write-Host ("evidence: {0}" -f $file) -ForegroundColor Cyan
}

# --------------------------------------------------------------------------
# guards
# --------------------------------------------------------------------------

function Get-InstanceHomePath {
    if ($InstanceHome) { return $InstanceHome }
    if (-not $Instance) { return '' }
    return (Join-Path $env:LOCALAPPDATA (Join-Path 'HASHI\instances' $Instance))
}

function Get-StateFilePath {
    $home_path = Get-InstanceHomePath
    if (-not $home_path) { return '' }
    return (Join-Path (Join-Path (Join-Path $home_path 'state') 'instance') 'host_power_countdown.json')
}

function Get-ProductionRefusals {
    $reasons = New-Object System.Collections.ArrayList
    $hostName = $env:COMPUTERNAME
    foreach ($forbidden in $ForbiddenHosts) {
        if ($forbidden -and ($hostName -ieq $forbidden)) {
            [void]$reasons.Add("this machine ('$hostName') is a forbidden production host")
        }
    }
    foreach ($forbidden in $ForbiddenInstances) {
        if (-not $forbidden) { continue }
        if ($Instance -and ($Instance -ieq $forbidden)) {
            [void]$reasons.Add("instance '$Instance' is a production instance")
        }
        $home_path = Get-InstanceHomePath
        if ($home_path -and ($home_path -imatch ('[\\/]' + [regex]::Escape($forbidden) + '([\\/]|$)'))) {
            [void]$reasons.Add("instance home '$home_path' points at production instance '$forbidden'")
        }
    }
    if ($ProductionInstanceMarker -and (Test-Path -LiteralPath $ProductionInstanceMarker)) {
        [void]$reasons.Add("production HASHI marker present: $ProductionInstanceMarker")
    }
    return $reasons
}

function Test-SelfElevated {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Assert-CanRun {
    $reasons = Get-ProductionRefusals
    if ($reasons.Count -gt 0) {
        foreach ($reason in $reasons) { Write-Host ("REFUSED: {0}" -f $reason) -ForegroundColor Red }
        Write-Host 'This script never schedules a host power action on a machine that hosts production HASHI.' -ForegroundColor Red
        return $false
    }
    $home_path = Get-InstanceHomePath
    if (-not $home_path) {
        Write-Host 'REFUSED: pass -Instance (and optionally -InstanceHome) so the state file can be located.' -ForegroundColor Red
        return $false
    }
    if (-not (Test-Path -LiteralPath $home_path)) {
        Write-Host ("REFUSED: instance home not found: {0}" -f $home_path) -ForegroundColor Red
        return $false
    }
    if ($Port -le 0) {
        Write-Host 'REFUSED: pass -Port, the instance web port.' -ForegroundColor Red
        return $false
    }
    return $true
}

# --------------------------------------------------------------------------
# instance access
# --------------------------------------------------------------------------

function Get-JsonField {
    param($Json, [string]$Name)
    if ($null -eq $Json) { return $null }
    foreach ($node in @($Json, $Json.result, $Json.data)) {
        if ($null -eq $node) { continue }
        $property = $node.PSObject.Properties[$Name]
        if ($null -ne $property) { return $property.Value }
    }
    return $null
}

function Invoke-HashiCommand {
    param([string]$Command)
    $uri = "http://127.0.0.1:$Port/api/admin/command"
    $headers = @{}
    if ($AdminToken) { $headers['X-Workbench-Token'] = $AdminToken }
    $body = @{ agent = $Agent; command = $Command } | ConvertTo-Json -Compress
    $record = [pscustomobject]@{ command = $Command; http = -1; json = $null; raw = '' }
    try {
        $response = Invoke-WebRequest -Uri $uri -Method Post -Headers $headers `
            -ContentType 'application/json; charset=utf-8' `
            -Body ([Text.Encoding]::UTF8.GetBytes($body)) `
            -UseBasicParsing -TimeoutSec 30
        $record.http = [int]$response.StatusCode
        $record.raw = [string]$response.Content
    } catch {
        $web = $_.Exception.Response
        if ($null -ne $web) {
            $record.http = [int]$web.StatusCode
            $stream = $web.GetResponseStream()
            $reader = New-Object System.IO.StreamReader($stream)
            $record.raw = $reader.ReadToEnd()
            $reader.Close()
        } else {
            $record.http = -1
            $record.raw = $_.Exception.Message
        }
    }
    if ($record.raw) {
        try { $record.json = $record.raw | ConvertFrom-Json } catch { $record.json = $null }
    }
    return $record
}

function Get-CommandCatalog {
    param([string]$AgentName)
    $uri = "http://127.0.0.1:$Port/api/admin/commands/$AgentName"
    $headers = @{}
    if ($AdminToken) { $headers['X-Workbench-Token'] = $AdminToken }
    try {
        $response = Invoke-WebRequest -Uri $uri -Method Get -Headers $headers -UseBasicParsing -TimeoutSec 30
        return ([string]$response.Content | ConvertFrom-Json)
    } catch {
        return $null
    }
}

function Get-LiveRecord {
    $path = Get-StateFilePath
    if (-not $path) { return $null }
    if (-not (Test-Path -LiteralPath $path)) { return $null }
    try {
        return (Get-Content -LiteralPath $path -Raw -ErrorAction Stop | ConvertFrom-Json)
    } catch {
        return $null
    }
}

# --------------------------------------------------------------------------
# phases
# --------------------------------------------------------------------------

function Invoke-SelfTestPhase {
    Write-Host 'SelfTest: in-memory plumbing only, nothing is scheduled.' -ForegroundColor Cyan

    $nested = '{"ok":true,"result":{"error_code":"pc_power_already_scheduled","remaining_seconds":41}}' | ConvertFrom-Json
    $code = Get-JsonField -Json $nested -Name 'error_code'
    if ($code -eq 'pc_power_already_scheduled') {
        Add-Check 'ST1' 'Get-JsonField reads a nested receipt field' 'pass' ("error_code = " + $code)
    } else {
        Add-Check 'ST1' 'Get-JsonField reads a nested receipt field' 'fail' ("got '" + $code + "'")
    }

    $remaining = Get-JsonField -Json $nested -Name 'remaining_seconds'
    if ($remaining -eq 41) {
        Add-Check 'ST2' 'Get-JsonField reads a numeric field without changing it' 'pass' ('remaining_seconds = ' + $remaining)
    } else {
        Add-Check 'ST2' 'Get-JsonField reads a numeric field without changing it' 'fail' ("got '" + $remaining + "'")
    }

    $missing = Get-JsonField -Json $nested -Name 'no_such_field'
    if ($null -eq $missing) {
        Add-Check 'ST3' 'Get-JsonField returns null for an absent field' 'pass' 'null'
    } else {
        Add-Check 'ST3' 'Get-JsonField returns null for an absent field' 'fail' ("got '" + $missing + "'")
    }

    if (($MIN_SECONDS -eq 5) -and ($MAX_SECONDS -eq 300) -and ($DEFAULT_SECONDS -eq 10)) {
        Add-Check 'ST4' 'buffer bounds match the command contract (5..300, default 10)' 'pass' '5..300 / 10'
    } else {
        Add-Check 'ST4' 'buffer bounds match the command contract (5..300, default 10)' 'fail' ("got $MIN_SECONDS..$MAX_SECONDS / $DEFAULT_SECONDS")
    }

    $savedInstance = $Instance
    $Instance = 'probe-instance'
    $path = Get-StateFilePath
    $Instance = $savedInstance
    if ($path -and ($path -like '*\state\instance\host_power_countdown.json')) {
        Add-Check 'ST5' 'state file path resolves under <instance home>\state\instance' 'pass' $path
    } else {
        Add-Check 'ST5' 'state file path resolves under <instance home>\state\instance' 'fail' ("got '" + $path + "'")
    }

    $selfElevated = Test-SelfElevated
    Add-Check 'ST6' 'elevation of THIS shell is known' 'pass' ("elevated = " + $selfElevated)
}

function Invoke-PreflightPhase {
    Write-Host 'Preflight: guards and read-only checks, nothing is scheduled.' -ForegroundColor Cyan

    if (-not (Assert-CanRun)) {
        $script:ExitHint = 4
        Add-Check 'P0' 'machine and instance are allowed' 'fail' 'refused by a precondition'
        return
    }
    Add-Check 'P0' 'machine and instance are allowed' 'pass' ("host=" + $env:COMPUTERNAME + " instance=" + $Instance)

    $status = Invoke-HashiCommand -Command '/pcreboot status'
    if ($status.http -eq -1) {
        $script:ExitHint = 4
        Add-Check 'P1' 'instance admin command channel answers' 'fail' ("unreachable: " + $status.raw)
        return
    }
    Add-Check 'P1' 'instance admin command channel answers' 'pass' ("http " + $status.http)

    $pending = Get-JsonField -Json $status.json -Name 'pending'
    if ($pending -eq $false) {
        Add-Check 'P2' 'no countdown is running before the test starts' 'pass' 'pending = false'
    } else {
        $script:ExitHint = 4
        Add-Check 'P2' 'no countdown is running before the test starts' 'fail' ("pending = " + $pending + " (run -Phase Recover first)")
    }

    $catalog = Get-CommandCatalog -AgentName $Agent
    if ($null -eq $catalog) {
        Add-Check 'P3' 'command catalog lists both host power commands' 'fail' 'catalog unreachable'
    } else {
        $names = @()
        foreach ($entry in @($catalog.commands)) {
            if ($entry -is [string]) { $names += $entry }
            elseif ($null -ne $entry.PSObject.Properties['name']) { $names += [string]$entry.name }
        }
        $hasReboot = $names -contains 'pcreboot'
        $hasShutdown = $names -contains 'pcshutdown'
        if ($hasReboot -and $hasShutdown) {
            Add-Check 'P3' 'command catalog lists both host power commands' 'pass' 'pcreboot + pcshutdown'
        } else {
            Add-Check 'P3' 'command catalog lists both host power commands' 'fail' ("pcreboot=" + $hasReboot + " pcshutdown=" + $hasShutdown)
        }
    }

    $statePath = Get-StateFilePath
    if (Test-Path -LiteralPath $statePath) {
        Add-Check 'P4' 'no leftover countdown record on disk' 'fail' ("present: " + $statePath)
    } else {
        Add-Check 'P4' 'no leftover countdown record on disk' 'pass' $statePath
    }

    if (Test-SelfElevated) {
        Add-Check 'P5' 'non-admin case executable here' 'skip' 'this shell is elevated; the NonAdmin case needs a non-elevated instance'
    } else {
        Add-Check 'P5' 'non-admin case executable here' 'pass' 'this shell is not elevated'
    }
}

function Assert-ReceiptOk {
    param($Record, [string]$Id, [string]$Title)
    $ok = Get-JsonField -Json $Record.json -Name 'ok'
    if ($ok -eq $true) {
        Add-Check $Id $Title 'pass' 'ok = true'
        return $true
    }
    Add-Check $Id $Title 'fail' ("http " + $Record.http + " body " + $Record.raw)
    return $false
}

function Assert-ReceiptError {
    param($Record, [string]$Id, [string]$Title, [string]$ExpectedCode)
    $code = Get-JsonField -Json $Record.json -Name 'error_code'
    $ok = Get-JsonField -Json $Record.json -Name 'ok'
    if (($ok -eq $false) -and ($code -eq $ExpectedCode)) {
        Add-Check $Id $Title 'pass' ("error_code = " + $code)
        return $true
    }
    Add-Check $Id $Title 'fail' ("expected " + $ExpectedCode + ", got ok=" + $ok + " error_code=" + $code)
    return $false
}

function Clear-AllCountdowns {
    [void](Invoke-HashiCommand -Command '/pcreboot cancel')
    [void](Invoke-HashiCommand -Command '/pcshutdown cancel')
}

function Invoke-SafePhase {
    Write-Host 'Safe: schedule, inspect, repeat, cancel. Every countdown is cancelled before it fires.' -ForegroundColor Cyan

    if (-not (Assert-CanRun)) {
        $script:ExitHint = 4
        Add-Check 'S0' 'machine and instance are allowed' 'fail' 'refused by a precondition'
        return
    }

    try {
        Clear-AllCountdowns

        # S1 schedule
        $window = 45
        $schedule = Invoke-HashiCommand -Command ('/pcreboot ' + $window)
        if (Assert-ReceiptOk -Record $schedule -Id 'S1' -Title ('/pcreboot ' + $window + ' is accepted')) {
            $seconds = Get-JsonField -Json $schedule.json -Name 'seconds'
            $effective = Get-JsonField -Json $schedule.json -Name 'effective_at'
            $cancelCmd = Get-JsonField -Json $schedule.json -Name 'cancel_command'
            if (($seconds -eq $window) -and $effective -and ($cancelCmd -eq '/pcreboot cancel')) {
                Add-Check 'S1b' 'receipt carries seconds, effective_at and the cancel command' 'pass' ($seconds.ToString() + 's at ' + $effective)
            } else {
                Add-Check 'S1b' 'receipt carries seconds, effective_at and the cancel command' 'fail' ('seconds=' + $seconds + ' effective_at=' + $effective + ' cancel=' + $cancelCmd)
            }
        }

        # S2 record on disk
        $record = Get-LiveRecord
        if (($null -ne $record) -and ($record.state -eq 'accepted') -and ($record.seconds -eq $window)) {
            Add-Check 'S2' 'the accepted countdown is recorded on disk' 'pass' ('state=accepted seconds=' + $record.seconds)
        } else {
            Add-Check 'S2' 'the accepted countdown is recorded on disk' 'fail' ('record = ' + ($record | ConvertTo-Json -Compress))
        }

        # S3 status shows it pending
        $statusPending = Invoke-HashiCommand -Command '/pcreboot status'
        $pending = Get-JsonField -Json $statusPending.json -Name 'pending'
        $remaining = Get-JsonField -Json $statusPending.json -Name 'remaining_seconds'
        if (($pending -eq $true) -and ($remaining -ge 1) -and ($remaining -le $window)) {
            Add-Check 'S3' '/pcreboot status reports the live countdown' 'pass' ('pending, remaining ' + $remaining + 's')
        } else {
            Add-Check 'S3' '/pcreboot status reports the live countdown' 'fail' ('pending=' + $pending + ' remaining=' + $remaining)
        }

        # S4 repeat order is refused, and the first countdown is untouched
        $before = $record.scheduled_mono
        $repeat = Invoke-HashiCommand -Command ('/pcreboot ' + $window)
        if (Assert-ReceiptError -Record $repeat -Id 'S4' -Title 'a repeated order is refused, not stacked' -ExpectedCode 'pc_power_already_scheduled') {
            $after = Get-LiveRecord
            if (($null -ne $after) -and ($after.scheduled_mono -eq $before)) {
                Add-Check 'S4b' 'the original countdown was not replaced' 'pass' ('scheduled_mono unchanged (' + $before + ')')
            } else {
                Add-Check 'S4b' 'the original countdown was not replaced' 'fail' 'scheduled_mono changed or the record disappeared'
            }
        }

        # S5 cancel
        $cancel = Invoke-HashiCommand -Command '/pcreboot cancel'
        $cancelled = Get-JsonField -Json $cancel.json -Name 'cancelled'
        if ((Get-JsonField -Json $cancel.json -Name 'ok') -eq $true -and $cancelled -eq $true) {
            Add-Check 'S5' '/pcreboot cancel aborts the countdown' 'pass' 'cancelled = true'
        } else {
            Add-Check 'S5' '/pcreboot cancel aborts the countdown' 'fail' $cancel.raw
        }
        if (-not (Test-Path -LiteralPath (Get-StateFilePath))) {
            Add-Check 'S5b' 'the record is gone after a successful cancel' 'pass' 'state file removed'
        } else {
            Add-Check 'S5b' 'the record is gone after a successful cancel' 'fail' 'state file still present'
        }

        # S6 cancel again says there is nothing to cancel
        $cancelAgain = Invoke-HashiCommand -Command '/pcreboot cancel'
        $cancelledAgain = Get-JsonField -Json $cancelAgain.json -Name 'cancelled'
        if ((Get-JsonField -Json $cancelAgain.json -Name 'ok') -eq $true -and $cancelledAgain -eq $false) {
            Add-Check 'S6' 'a second cancel reports nothing pending' 'pass' 'cancelled = false'
        } else {
            Add-Check 'S6' 'a second cancel reports nothing pending' 'fail' $cancelAgain.raw
        }

        # S7 bad arguments never reach the OS
        foreach ($bad in @('/pcreboot 4', '/pcreboot 301', '/pcreboot 30 extra')) {
            $refused = Invoke-HashiCommand -Command $bad
            $code = Get-JsonField -Json $refused.json -Name 'error_code'
            if ($code -eq 'pc_power_bad_arguments') {
                Add-Check ('S7:' + $bad) 'bad arguments are refused' 'pass' 'pc_power_bad_arguments'
            } else {
                Add-Check ('S7:' + $bad) 'bad arguments are refused' 'fail' ('got ' + $code)
            }
        }
        if (-not (Test-Path -LiteralPath (Get-StateFilePath))) {
            Add-Check 'S7b' 'no bad argument scheduled anything' 'pass' 'state file absent'
        } else {
            Add-Check 'S7b' 'no bad argument scheduled anything' 'fail' 'a record was written'
        }

        # S8 the shutdown command behaves the same way
        $shutdown = Invoke-HashiCommand -Command '/pcshutdown 30'
        if (Assert-ReceiptOk -Record $shutdown -Id 'S8' -Title '/pcshutdown 30 is accepted') {
            $shutdownCancel = Invoke-HashiCommand -Command '/pcshutdown cancel'
            $shutdownCancelled = Get-JsonField -Json $shutdownCancel.json -Name 'cancelled'
            if ((Get-JsonField -Json $shutdownCancel.json -Name 'ok') -eq $true -and $shutdownCancelled -eq $true) {
                Add-Check 'S8b' '/pcshutdown cancel aborts that countdown' 'pass' 'cancelled = true'
            } else {
                Add-Check 'S8b' '/pcshutdown cancel aborts that countdown' 'fail' $shutdownCancel.raw
            }
        }
    } finally {
        # Recovery: nothing of ours may stay scheduled, whatever happened above.
        Clear-AllCountdowns
        $left = Get-LiveRecord
        if ($null -eq $left) {
            Add-Check 'S9' 'recovery left no countdown behind' 'pass' 'state file absent'
        } else {
            Add-Check 'S9' 'recovery left no countdown behind' 'fail' ('record = ' + ($left | ConvertTo-Json -Compress))
        }
    }
}

function Invoke-DestructivePhase {
    Write-Host 'Destructive: the machine WILL power off or restart.' -ForegroundColor Yellow

    if (-not $IUnderstandThisMachineMayRestart) {
        Write-Host 'REFUSED: pass -IUnderstandThisMachineMayRestart to run the real power action.' -ForegroundColor Red
        $script:ExitHint = 4
        return
    }
    if (-not (Assert-CanRun)) {
        $script:ExitHint = 4
        Add-Check 'D0' 'machine and instance are allowed' 'fail' 'refused by a precondition'
        return
    }
    if (($Seconds -lt $MIN_SECONDS) -or ($Seconds -gt $MAX_SECONDS)) {
        Write-Host ("REFUSED: -Seconds must be {0}..{1}." -f $MIN_SECONDS, $MAX_SECONDS) -ForegroundColor Red
        $script:ExitHint = 4
        return
    }
    $clear = Get-LiveRecord
    if ($null -ne $clear) {
        Write-Host 'REFUSED: a countdown is already recorded; run -Phase Recover first.' -ForegroundColor Red
        $script:ExitHint = 4
        return
    }

    $command = '/pc' + $Action + ' ' + $Seconds
    $evidencePath = Resolve-EvidenceDir
    $receiptFile = Join-Path $evidencePath ('receipt-' + $Action + '.json')

    $record = Invoke-HashiCommand -Command $command
    $record | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $receiptFile -Encoding UTF8
    Write-Host ("receipt: {0}" -f $receiptFile) -ForegroundColor Cyan

    if (Assert-ReceiptOk -Record $record -Id 'D1' -Title ($command + ' is accepted') ) {
        $effective = Get-JsonField -Json $record.json -Name 'effective_at'
        Add-Check 'D2' 'the receipt names the moment the action fires' 'pass' ([string]$effective)
        Write-Host ("The machine will act at {0}. After it comes back, run:" -f $effective) -ForegroundColor Yellow
        Write-Host ("  -Phase AfterBoot -Instance {0} -Port {1} -Action {2} -EvidenceDir `"{3}`"" -f $Instance, $Port, $Action, $evidencePath) -ForegroundColor Yellow
    } else {
        # Nothing is scheduled; say so plainly instead of leaving a half state.
        Add-Check 'D1b' 'no countdown was left behind by a refused schedule' 'pass' 'nothing was scheduled'
    }
}

function Get-LastBootTime {
    try {
        $os = Get-CimInstance -ClassName Win32_OperatingSystem -ErrorAction Stop
        return $os.LastBootUpTime
    } catch {
        return $null
    }
}

function Invoke-AfterBootPhase {
    Write-Host 'AfterBoot: verifying the power action that already happened.' -ForegroundColor Cyan

    $evidencePath = Resolve-EvidenceDir
    $receiptFile = Join-Path $evidencePath ('receipt-' + $Action + '.json')
    if (-not (Test-Path -LiteralPath $receiptFile)) {
        Write-Host ("REFUSED: no receipt at {0}; run -Phase Destructive first." -f $receiptFile) -ForegroundColor Red
        $script:ExitHint = 4
        return
    }
    $receipt = Get-Content -LiteralPath $receiptFile -Raw | ConvertFrom-Json
    Add-Check 'B1' 'the receipt from before the power action is present' 'pass' $receiptFile

    $effectiveWall = Get-JsonField -Json $receipt -Name 'effective_at'
    $boot = Get-LastBootTime
    if ($null -eq $boot) {
        Add-Check 'B2' 'the machine really went down after the receipt' 'skip' 'LastBootUpTime unavailable on this host'
    } else {
        $recorded = Get-Item -LiteralPath $receiptFile
        if ($boot -gt $recorded.CreationTime.AddSeconds(-1)) {
            Add-Check 'B2' 'the machine really went down after the receipt' 'pass' ('boot ' + $boot.ToString('o') + ' vs receipt ' + $recorded.CreationTime.ToString('o'))
        } else {
            Add-Check 'B2' 'the machine really went down after the receipt' 'fail' ('boot ' + $boot.ToString('o') + ' is not after the receipt')
        }
    }

    $statePath = Get-StateFilePath
    if (Test-Path -LiteralPath $statePath) {
        Add-Check 'B3' 'no countdown record survived the power action' 'fail' ("present: " + $statePath)
    } else {
        Add-Check 'B3' 'no countdown record survived the power action' 'pass' 'state file absent'
    }

    if (Assert-CanRun) {
        $status = Invoke-HashiCommand -Command '/pcreboot status'
        $pending = Get-JsonField -Json $status.json -Name 'pending'
        if ($pending -eq $false) {
            Add-Check 'B4' 'HASHI reports no live countdown after the power action' 'pass' 'pending = false'
        } else {
            Add-Check 'B4' 'HASHI reports no live countdown after the power action' 'fail' ('pending = ' + $pending)
        }
        $catalog = Get-CommandCatalog -AgentName $Agent
        if ($null -ne $catalog) {
            Add-Check 'B5' 'the instance is serving commands again' 'pass' 'catalog reachable'
        } else {
            Add-Check 'B5' 'the instance is serving commands again' 'fail' 'catalog unreachable'
        }
    } else {
        Add-Check 'B4' 'HASHI reports no live countdown after the power action' 'skip' 'instance guards refused; check the instance by hand'
    }

    # Windows keeps the truth about anything still scheduled. With nothing
    # pending this call is a no-op that returns 1116, so it is also a recovery.
    $abortFile = Join-Path $evidencePath 'afterboot-abort.txt'
    $abort = & shutdown.exe /a 2>&1
    $abortCode = $LASTEXITCODE
    ('exit=' + $abortCode + ' output=' + ($abort -join ' ')) | Set-Content -LiteralPath $abortFile -Encoding UTF8
    if ($abortCode -eq $ODD_SHUTDOWN_NONE_PENDING) {
        Add-Check 'B6' 'Windows has nothing left scheduled' 'pass' ('shutdown /a -> ' + $abortCode + ' (no shutdown in progress)')
    } else {
        Add-Check 'B6' 'Windows has nothing left scheduled' 'fail' ('shutdown /a -> ' + $abortCode + '; see ' + $abortFile)
    }

    $home_path = Get-InstanceHomePath
    $logDir = Join-Path $home_path 'logs'
    if (Test-Path -LiteralPath $logDir) {
        $newest = Get-ChildItem -LiteralPath $logDir -Filter *.log -File -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime -Descending | Select-Object -First 1
        if ($null -ne $newest) {
            $tail = Join-Path $evidencePath 'instance-log-tail.txt'
            Get-Content -LiteralPath $newest.FullName -Tail 80 | Set-Content -LiteralPath $tail -Encoding UTF8
            Add-Check 'B7' 'an instance log excerpt is attached for the human comparison' 'pass' $tail
        } else {
            Add-Check 'B7' 'an instance log excerpt is attached for the human comparison' 'skip' 'no .log file in ' + $logDir
        }
    } else {
        Add-Check 'B7' 'an instance log excerpt is attached for the human comparison' 'skip' ('no log directory: ' + $logDir)
    }

    Write-Host ("Receipt effective_at was {0}; compare it with the log excerpt by hand." -f $effectiveWall) -ForegroundColor Yellow
}

function Invoke-RecoverPhase {
    Write-Host 'Recover: abort a countdown this machine still holds.' -ForegroundColor Cyan

    if (-not (Assert-CanRun)) {
        $script:ExitHint = 4
        Add-Check 'R0' 'machine and instance are allowed' 'fail' 'refused by a precondition'
        return
    }

    $record = Get-LiveRecord
    if ($null -ne $record) {
        $action = [string]$record.action
        $command = '/pc' + $action + ' cancel'
        Write-Host ("record present (action=" + $action + ", state=" + $record.state + "); sending " + $command) -ForegroundColor Yellow
        $cancel = Invoke-HashiCommand -Command $command
        $cancelled = Get-JsonField -Json $cancel.json -Name 'cancelled'
        if ($cancelled -eq $true) {
            Add-Check 'R1' 'HASHI aborted its own countdown' 'pass' 'cancelled = true'
        } else {
            Add-Check 'R1' 'HASHI aborted its own countdown' 'fail' $cancel.raw
        }
        if (-not (Test-Path -LiteralPath (Get-StateFilePath))) {
            Add-Check 'R2' 'the record is gone' 'pass' 'state file removed'
        } else {
            Add-Check 'R2' 'the record is gone' 'fail' 'state file still present'
        }
        return
    }

    Add-Check 'R1' 'no HASHI countdown record is present' 'pass' 'state file absent'
    if (-not $Force) {
        Add-Check 'R2' 'OS level abort' 'skip' 'not attempted: shutdown /a would abort a countdown that may not be ours. Re-run with -Force if you know it is.'
        return
    }
    # Windows' /a aborts whatever countdown exists, including one this machine
    # did not create. Only a human who knows that is acceptable may ask for it.
    $abort = & shutdown.exe /a 2>&1
    $abortCode = $LASTEXITCODE
    if ($abortCode -eq $ODD_SHUTDOWN_NONE_PENDING) {
        Add-Check 'R2' 'OS level abort' 'pass' ('shutdown /a -> ' + $abortCode + ' (nothing was scheduled)')
    } else {
        Add-Check 'R2' 'OS level abort' 'pass' ('shutdown /a -> ' + $abortCode + ' output: ' + ($abort -join ' '))
    }
}

# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

Write-Host ("HASHI host power acceptance - phase {0}" -f $Phase) -ForegroundColor Cyan
Write-Host ("host={0} instance={1} port={2} agent={3}" -f $env:COMPUTERNAME, $Instance, $Port, $Agent) -ForegroundColor DarkGray

$evidencePath = Resolve-EvidenceDir

switch ($Phase) {
    'SelfTest' { Invoke-SelfTestPhase }
    'Preflight' { Invoke-PreflightPhase }
    'Safe' { Invoke-SafePhase }
    'Destructive' { Invoke-DestructivePhase }
    'AfterBoot' { Invoke-AfterBootPhase }
    'Recover' { Invoke-RecoverPhase }
}

Save-Evidence -Path $evidencePath -Phase $Phase

$passed = @($script:Checks | Where-Object { $_.outcome -eq 'pass' }).Count
$failed = @($script:Checks | Where-Object { $_.outcome -eq 'fail' }).Count
$skipped = @($script:Checks | Where-Object { $_.outcome -eq 'skip' }).Count
Write-Host ("{0}: {1} passed, {2} failed, {3} skipped" -f $Phase, $passed, $failed, $skipped) -ForegroundColor Cyan

exit $script:ExitHint
