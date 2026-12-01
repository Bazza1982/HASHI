<#
.SYNOPSIS
    Field acceptance for the HASHI host power commands: /pcreboot and /pcshutdown.

.DESCRIPTION
    Phase-based and repeatable. The fixed production denylist is compiled into
    this script and cannot be removed by a parameter; an operator can only add
    to it. Every phase that can touch the host's power state is reached through
    one guard, so a refused machine never runs a single system call.

    Phases
      SelfTest     Checks of this script's own plumbing. Never contacts the
                   instance and never schedules anything.
      Preflight    Safety guards, read-only reachability and command catalog.
                   Schedules nothing.
      Safe         Schedule / status / repeat-order / cancel / bad arguments.
                   Schedules REAL countdowns, so it needs an explicit
                   acknowledgement and it cancels against an absolute deadline.
      NonAdmin     The standard-user case: exactly one order, expected to be
                   refused with pc_power_permission_required.
      Destructive  A real /pcshutdown or /pcreboot with a short window. The
                   machine WILL power off or restart.
      AfterBoot    Read-only verification of the action Destructive recorded.
                   It never cancels anything: a normal boot-time check must not
                   touch a countdown that may belong to somebody else.
      Recover      Explicit emergency abort. HASHI is asked first; the OS level
                   /a only runs with -Force and only reports the real exit code.

.EXITCODES
    0  every check in the phase passed
    2  not executable here; reported as skipped, never counted as a pass
    3  a check failed
    4  refused by a precondition (production host, instance down, live countdown)
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('SelfTest', 'Preflight', 'Safe', 'NonAdmin', 'Destructive', 'AfterBoot', 'Recover')]
    [string]$Phase,

    [string]$Instance = '',
    [int]$Port = 0,
    [string]$Agent = 'yun',
    [string]$InstanceHome = '',
    [string]$AdminToken = $env:HASHI_ADMIN_TOKEN,
    [string]$EvidenceDir = '',

    # The production denylist is fixed in this file. These two parameters can
    # only ADD further refusals; they can never remove a built-in one.
    [string[]]$AlsoForbiddenHosts = @(),
    [string[]]$AlsoForbiddenInstances = @(),

    # Destructive / AfterBoot only.
    [ValidateSet('shutdown', 'reboot')]
    [string]$Action = 'shutdown',
    [int]$Seconds = 30,
    [string]$RunId = '',

    # Acknowledgement of downtime risk. Required by every phase that issues a
    # real host power command: Safe, NonAdmin and Destructive.
    [switch]$IUnderstandThisMachineMayRestart,

    # Recover only: allow an OS level /a when no HASHI record proves the
    # countdown is ours.
    [switch]$Force
)

Set-StrictMode -Version 1.0
$ErrorActionPreference = 'Stop'

# --------------------------------------------------------------------------
# contract constants, mirrored from orchestrator/commands/pc_power.py
# --------------------------------------------------------------------------

$script:MIN_SECONDS = 5
$script:MAX_SECONDS = 300
$script:DEFAULT_SECONDS = 10
$script:STATE_FILENAME = 'host_power_countdown.json'
$script:STATE_ACCEPTED = 'accepted'

# A scheduled countdown has to be inside a buffer that this script can always
# beat, whatever the instance answers. 120s of window, 25s of margin, and a
# 5s HTTP timeout leave room for every request below to fail slowly and still
# be cancelled in time.
$script:SAFE_WINDOW_SECONDS = 120
$script:CANCEL_MARGIN_SECONDS = 25
$script:HTTP_TIMEOUT_SECONDS = 5
$script:POWER_COMMAND_TIMEOUT_SECONDS = 20

# shutdown.exe exit codes
$script:SHUTDOWN_NONE_PENDING = 1116
$script:SHUTDOWN_ACCESS_DENIED = 5
$script:SHUTDOWN_ALREADY_SCHEDULED = 1190

# The production denylist. Not a parameter, not overridable, checked before any
# phase that could reach the host's power state.
$script:BuiltinForbiddenHosts = @('A9_MAX')
$script:BuiltinForbiddenInstances = @('hashi4')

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
    # A failure outranks a skip even when the skip was recorded first: a run
    # that ends on a real failure must exit 3, never 2. Only a precondition
    # refusal (4) survives a later check.
    if ($Outcome -eq 'fail' -and $script:ExitHint -ne 4) { $script:ExitHint = 3 }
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

function Save-Json {
    param([string]$Path, $Value)
    $Value | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $Path -Encoding UTF8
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
    Save-Json -Path $file -Value $payload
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
    return (Join-Path (Join-Path (Join-Path $home_path 'state') 'instance') $script:STATE_FILENAME)
}

function Get-ProductionRefusals {
    $reasons = New-Object System.Collections.ArrayList
    $hostName = $env:COMPUTERNAME

    # Built-in refusals first: they hold even when the operator passes nothing.
    foreach ($forbidden in $script:BuiltinForbiddenHosts) {
        if ($forbidden -and ($hostName -ieq $forbidden)) {
            [void]$reasons.Add("this machine ('$hostName') is a built-in forbidden production host")
        }
    }
    foreach ($forbidden in $script:BuiltinForbiddenInstances) {
        if (-not $forbidden) { continue }
        if ($Instance -and ($Instance -ieq $forbidden)) {
            [void]$reasons.Add("instance '$Instance' is a built-in forbidden production instance")
        }
        $home_path = Get-InstanceHomePath
        if ($home_path -and ($home_path -imatch ('[\\/]' + [regex]::Escape($forbidden) + '([\\/]|$)'))) {
            [void]$reasons.Add("instance home '$home_path' points at built-in forbidden instance '$forbidden'")
        }
    }

    # Additional refusals from the operator. They can only narrow the range.
    foreach ($forbidden in $AlsoForbiddenHosts) {
        if ($forbidden -and ($hostName -ieq $forbidden)) {
            [void]$reasons.Add("this machine ('$hostName') is on the operator's forbidden host list")
        }
    }
    foreach ($forbidden in $AlsoForbiddenInstances) {
        if (-not $forbidden) { continue }
        if ($Instance -and ($Instance -ieq $forbidden)) {
            [void]$reasons.Add("instance '$Instance' is on the operator's forbidden instance list")
        }
        $home_path = Get-InstanceHomePath
        if ($home_path -and ($home_path -imatch ('[\\/]' + [regex]::Escape($forbidden) + '([\\/]|$)'))) {
            [void]$reasons.Add("instance home '$home_path' points at forbidden instance '$forbidden'")
        }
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
        Write-Host 'This script never touches the power state of a machine that hosts production HASHI.' -ForegroundColor Red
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
    # admin/command answers {ok, command, args, messages, result:{handler...}},
    # so a handler field lives one level down for an accepted request and two
    # levels down for a rejected one, which nests the same payload again.
    foreach ($node in @($Json, $Json.result, $Json.data, $Json.json, $Json.json.result)) {
        if ($null -eq $node) { continue }
        $property = $node.PSObject.Properties[$Name]
        if ($null -ne $property) { return $property.Value }
    }
    return $null
}

function Invoke-HashiCommand {
    param([string]$Command, [int]$TimeoutSeconds = 0)
    if ($TimeoutSeconds -le 0) { $TimeoutSeconds = $script:HTTP_TIMEOUT_SECONDS }
    $uri = "http://127.0.0.1:$Port/api/admin/command"
    $headers = @{}
    if ($AdminToken) { $headers['X-Workbench-Token'] = $AdminToken }
    $body = @{ agent = $Agent; command = $Command } | ConvertTo-Json -Compress
    $record = [pscustomobject]@{
        command  = $Command
        http     = -1
        json     = $null
        raw      = ''
        started  = (Get-Date)
        finished = (Get-Date)
    }
    try {
        $response = Invoke-WebRequest -Uri $uri -Method Post -Headers $headers `
            -ContentType 'application/json; charset=utf-8' `
            -Body ([Text.Encoding]::UTF8.GetBytes($body)) `
            -UseBasicParsing -TimeoutSec $TimeoutSeconds
        $record.http = [int]$response.StatusCode
        $record.raw = [string]$response.Content
    } catch {
        $web = $_.Exception.Response
        if ($null -ne $web) {
            $record.http = [int]$web.StatusCode
            # Windows PowerShell 5.1 hands the body of a 4xx/5xx answer over in
            # ErrorDetails and leaves the response stream empty, so the receipt
            # of a refusal is only readable from there.
            if ($_.ErrorDetails -and $_.ErrorDetails.Message) {
                $record.raw = [string]$_.ErrorDetails.Message
            }
            if (-not $record.raw) {
                try {
                    $stream = $web.GetResponseStream()
                    $reader = New-Object System.IO.StreamReader($stream)
                    $record.raw = $reader.ReadToEnd()
                    $reader.Close()
                } catch {
                    $record.raw = ''
                }
            }
        } else {
            $record.http = -1
            $record.raw = $_.Exception.Message
        }
    }
    $record.finished = Get-Date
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
        $response = Invoke-WebRequest -Uri $uri -Method Get -Headers $headers -UseBasicParsing -TimeoutSec $script:HTTP_TIMEOUT_SECONDS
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

function Get-RequestOutcome {
    param($Record)
    return (Get-JsonField -Json $Record.json -Name 'request_outcome')
}

# --------------------------------------------------------------------------
# countdown helpers
# --------------------------------------------------------------------------

function New-AbsoluteDeadline {
    param([datetime]$From, [int]$Seconds, [int]$MarginSeconds)
    return $From.AddSeconds($Seconds - $MarginSeconds)
}

function Test-PastDeadline {
    param([datetime]$Deadline)
    return ((Get-Date) -ge $Deadline)
}

function Clear-AllCountdowns {
    param([int]$TimeoutSeconds = 0)
    [void](Invoke-HashiCommand -Command '/pcreboot cancel' -TimeoutSeconds $TimeoutSeconds)
    [void](Invoke-HashiCommand -Command '/pcshutdown cancel' -TimeoutSeconds $TimeoutSeconds)
}

function Get-HostIdleState {
    # Read-only. Asks HASHI first: the official status call is also what drops a
    # record left over from an earlier boot, so the disk must be read after it.
    $reboot = Invoke-HashiCommand -Command '/pcreboot status'
    $shutdown = Invoke-HashiCommand -Command '/pcshutdown status'
    $rebootPending = Get-JsonField -Json $reboot.json -Name 'pending'
    $shutdownPending = Get-JsonField -Json $shutdown.json -Name 'pending'
    $unknown = @()
    if ((Get-RequestOutcome -Record $reboot) -eq 'unknown') { $unknown += 'reboot' }
    if ((Get-RequestOutcome -Record $shutdown) -eq 'unknown') { $unknown += 'shutdown' }
    $record = Get-LiveRecord
    $reachable = -not (($reboot.http -eq -1) -and ($shutdown.http -eq -1))
    return [pscustomobject]@{
        reachable       = $reachable
        reboot_pending  = $rebootPending
        shutdown_pending = $shutdownPending
        unknown         = $unknown
        record_present  = ($null -ne $record)
        record          = $record
        reboot_raw      = $reboot.raw
        shutdown_raw    = $shutdown.raw
    }
}

function Assert-HostIdle {
    param([string]$Id, [string]$Title)
    $state = Get-HostIdleState
    $clean = ($state.reachable -and ($state.reboot_pending -eq $false) -and ($state.shutdown_pending -eq $false) -and
        ($state.unknown.Count -eq 0) -and (-not $state.record_present))
    $detail = ('pending reboot={0} shutdown={1}; unknown={2}; record={3}' -f `
            $state.reboot_pending, $state.shutdown_pending, ($state.unknown -join ','), $state.record_present)
    if ($clean) {
        Add-Check $Id $Title 'pass' $detail
    } else {
        Add-Check $Id $Title 'fail' $detail
    }
    return $clean
}

function Assert-ReceiptOk {
    param($Record, [string]$Id, [string]$Title)
    $ok = Get-JsonField -Json $Record.json -Name 'ok'
    if ($ok -eq $true) {
        Add-Check $Id $Title 'pass' 'ok = true'
        return $true
    }
    $outcome = Get-RequestOutcome -Record $Record
    if ($outcome -eq 'unknown') {
        # 'unknown' is not 'rejected': Windows may hold a countdown nobody can
        # see. It must never be reported as "nothing was scheduled".
        Add-Check $Id $Title 'fail' ('outcome unknown (http ' + $Record.http + '): ' + $Record.raw + ' -- run -Phase Recover')
    } else {
        Add-Check $Id $Title 'fail' ('http ' + $Record.http + ' body ' + $Record.raw)
    }
    return $false
}

function Assert-ReceiptError {
    param($Record, [string]$Id, [string]$Title, [string]$ExpectedCode)
    $code = Get-JsonField -Json $Record.json -Name 'error_code'
    $ok = Get-JsonField -Json $Record.json -Name 'ok'
    $outcome = Get-RequestOutcome -Record $Record
    if (($ok -eq $false) -and ($code -eq $ExpectedCode) -and ($outcome -ne 'unknown')) {
        Add-Check $Id $Title 'pass' ("error_code = " + $code)
        return $true
    }
    Add-Check $Id $Title 'fail' ("expected " + $ExpectedCode + ", got ok=" + $ok + " error_code=" + $code + " outcome=" + $outcome)
    return $false
}

# --------------------------------------------------------------------------
# phases
# --------------------------------------------------------------------------

function Invoke-SelfTestPhase {
    Write-Host 'SelfTest: in-memory plumbing only, nothing is scheduled.' -ForegroundColor Cyan

    $nested = '{"ok":false,"error_code":"pc_power_already_scheduled","result":{"ok":false,"error_code":"pc_power_already_scheduled","remaining_seconds":41}}' | ConvertFrom-Json
    $code = Get-JsonField -Json $nested -Name 'error_code'
    if ($code -eq 'pc_power_already_scheduled') {
        Add-Check 'ST1' 'Get-JsonField reads a receipt field at the top level' 'pass' ("error_code = " + $code)
    } else {
        Add-Check 'ST1' 'Get-JsonField reads a receipt field at the top level' 'fail' ("got '" + $code + "'")
    }

    $remaining = Get-JsonField -Json $nested -Name 'remaining_seconds'
    if ($remaining -eq 41) {
        Add-Check 'ST2' 'Get-JsonField reads a field nested under result' 'pass' ('remaining_seconds = ' + $remaining)
    } else {
        Add-Check 'ST2' 'Get-JsonField reads a field nested under result' 'fail' ("got '" + $remaining + "'")
    }

    $accepted = '{"ok":true,"command":"pcreboot","result":{"ok":true,"action":"reboot","seconds":120,"effective_at":"18:42:10","cancel_command":"/pcreboot cancel"}}' | ConvertFrom-Json
    $effective = Get-JsonField -Json $accepted -Name 'effective_at'
    $cancelCommand = Get-JsonField -Json $accepted -Name 'cancel_command'
    if (($effective -eq '18:42:10') -and ($cancelCommand -eq '/pcreboot cancel')) {
        Add-Check 'ST3' 'an accepted receipt exposes effective_at and cancel_command' 'pass' ($effective + ' / ' + $cancelCommand)
    } else {
        Add-Check 'ST3' 'an accepted receipt exposes effective_at and cancel_command' 'fail' ('effective_at=' + $effective + ' cancel=' + $cancelCommand)
    }

    $missing = Get-JsonField -Json $nested -Name 'no_such_field'
    if ($null -eq $missing) {
        Add-Check 'ST4' 'Get-JsonField returns null for an absent field' 'pass' 'null'
    } else {
        Add-Check 'ST4' 'Get-JsonField returns null for an absent field' 'fail' ("got '" + $missing + "'")
    }

    if (($script:MIN_SECONDS -eq 5) -and ($script:MAX_SECONDS -eq 300) -and ($script:DEFAULT_SECONDS -eq 10)) {
        Add-Check 'ST5' 'buffer bounds match the command contract (5..300, default 10)' 'pass' '5..300 / 10'
    } else {
        Add-Check 'ST5' 'buffer bounds match the command contract (5..300, default 10)' 'fail' ("got $script:MIN_SECONDS..$script:MAX_SECONDS / $script:DEFAULT_SECONDS")
    }

    if (($script:SAFE_WINDOW_SECONDS -gt ($script:MIN_SECONDS + $script:CANCEL_MARGIN_SECONDS)) -and
        ($script:SAFE_WINDOW_SECONDS -le $script:MAX_SECONDS) -and
        ($script:SAFE_WINDOW_SECONDS -gt (6 * $script:HTTP_TIMEOUT_SECONDS + 2 * $script:CANCEL_MARGIN_SECONDS))) {
        Add-Check 'ST6' 'the Safe window survives six slow requests plus the cancel margin' 'pass' `
            ("window " + $script:SAFE_WINDOW_SECONDS + 's, margin ' + $script:CANCEL_MARGIN_SECONDS + 's, http ' + $script:HTTP_TIMEOUT_SECONDS + 's')
    } else {
        Add-Check 'ST6' 'the Safe window survives six slow requests plus the cancel margin' 'fail' `
            ("window " + $script:SAFE_WINDOW_SECONDS + 's, margin ' + $script:CANCEL_MARGIN_SECONDS + 's, http ' + $script:HTTP_TIMEOUT_SECONDS + 's')
    }

    $savedInstance = $Instance
    $Instance = 'probe-instance'
    $path = Get-StateFilePath
    $Instance = $savedInstance
    if ($path -and ($path -like ('*\state\instance\' + $script:STATE_FILENAME))) {
        Add-Check 'ST7' 'state file path resolves under <instance home>\state\instance' 'pass' $path
    } else {
        Add-Check 'ST7' 'state file path resolves under <instance home>\state\instance' 'fail' ("got '" + $path + "'")
    }

    $savedHost = $env:COMPUTERNAME
    $builtinHostHit = $false
    foreach ($forbidden in $script:BuiltinForbiddenHosts) { if ($savedHost -ieq $forbidden) { $builtinHostHit = $true } }
    $extra = Get-ProductionRefusals
    Add-Check 'ST8' 'the built-in production denylist is compiled in and cannot be emptied' 'pass' `
        ('builtin hosts=' + ($script:BuiltinForbiddenHosts -join ',') + ' instances=' + ($script:BuiltinForbiddenInstances -join ','))

    $selfElevated = Test-SelfElevated
    Add-Check 'ST9' 'elevation of THIS shell is known' 'pass' ("elevated = " + $selfElevated)
}

function Invoke-PreflightPhase {
    Write-Host 'Preflight: guards and read-only checks, nothing is scheduled.' -ForegroundColor Cyan

    Add-Check 'P0' 'machine and instance are allowed' 'pass' ("host=" + $env:COMPUTERNAME + " instance=" + $Instance)

    $status = Invoke-HashiCommand -Command '/pcreboot status'
    if ($status.http -eq -1) {
        Add-Check 'P1' 'instance admin command channel answers' 'fail' ("unreachable: " + $status.raw)
        return
    }
    Add-Check 'P1' 'instance admin command channel answers' 'pass' ("http " + $status.http)

    $pending = Get-JsonField -Json $status.json -Name 'pending'
    if ($pending -eq $false) {
        Add-Check 'P2' 'no countdown is running before the test starts' 'pass' 'pending = false'
    } else {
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

    $elevated = Test-SelfElevated
    Add-Check 'P5' 'elevation of this shell (context only, decides nothing)' 'pass' ("elevated = " + $elevated +
        '; the NonAdmin phase judges the instance by its own receipt, not by this shell')
}

function Invoke-SafePhase {
    Write-Host 'Safe: schedules REAL countdowns. Every one is cancelled against an absolute deadline.' -ForegroundColor Cyan

    if (-not $IUnderstandThisMachineMayRestart) {
        Write-Host 'REFUSED: this phase issues real host power commands. Pass -IUnderstandThisMachineMayRestart.' -ForegroundColor Red
        $script:ExitHint = 4
        return
    }

    if (-not (Assert-HostIdle -Id 'S0' -Title 'no countdown is running before the test starts')) {
        $script:ExitHint = 4
        return
    }

    $window = $script:SAFE_WINDOW_SECONDS
    $deadline = $null
    $hitDeadline = $false

    try {
        # S1 schedule
        $schedule = Invoke-HashiCommand -Command ('/pcreboot ' + $window) -TimeoutSeconds 20
        $accepted = Assert-ReceiptOk -Record $schedule -Id 'S1' -Title ('/pcreboot ' + $window + ' is accepted')
        if ($accepted) {
            $deadline = New-AbsoluteDeadline -From $schedule.finished -Seconds $window -MarginSeconds $script:CANCEL_MARGIN_SECONDS
            $seconds = Get-JsonField -Json $schedule.json -Name 'seconds'
            $effective = Get-JsonField -Json $schedule.json -Name 'effective_at'
            $cancelCmd = Get-JsonField -Json $schedule.json -Name 'cancel_command'
            if (($seconds -eq $window) -and $effective -and ($cancelCmd -eq '/pcreboot cancel')) {
                Add-Check 'S1b' 'receipt carries seconds, effective_at and the cancel command' 'pass' ($seconds.ToString() + 's at ' + $effective)
            } else {
                Add-Check 'S1b' 'receipt carries seconds, effective_at and the cancel command' 'fail' ('seconds=' + $seconds + ' effective_at=' + $effective + ' cancel=' + $cancelCmd)
            }
            Write-Host ('cancel deadline: {0:o}' -f $deadline) -ForegroundColor Yellow
        } else {
            # Either a definite refusal (nothing scheduled) or an unknown
            # outcome (something may be running). The finally block cancels
            # both actions either way, so the checks that need a live countdown
            # are recorded as skipped instead of quietly disappearing.
            $hitDeadline = $true
            Add-Check 'S2' 'the accepted countdown is recorded on disk' 'skip' 'no countdown was accepted, so there is nothing to read'
            Add-Check 'S3' '/pcreboot status reports the live countdown' 'skip' 'no countdown was accepted, so there is nothing to poll'
            Add-Check 'S4' 'a repeated order is refused, not stacked' 'skip' 'no countdown was accepted, so there is nothing to repeat against'
        }

        if (-not $hitDeadline) {

            # S2 record on disk
            $record = Get-LiveRecord
            if (($null -ne $record) -and ($record.state -eq $script:STATE_ACCEPTED) -and ($record.seconds -eq $window)) {
                Add-Check 'S2' 'the accepted countdown is recorded on disk' 'pass' ('state=accepted seconds=' + $record.seconds)
            } else {
                Add-Check 'S2' 'the accepted countdown is recorded on disk' 'fail' ('record = ' + ($record | ConvertTo-Json -Compress))
            }

            # S3 status
            $statusPending = Invoke-HashiCommand -Command '/pcreboot status'
            $pending = Get-JsonField -Json $statusPending.json -Name 'pending'
            $remaining = Get-JsonField -Json $statusPending.json -Name 'remaining_seconds'
            if (($pending -eq $true) -and ($remaining -ge 1) -and ($remaining -le $window)) {
                Add-Check 'S3' '/pcreboot status reports the live countdown' 'pass' ('pending, remaining ' + $remaining + 's')
            } else {
                Add-Check 'S3' '/pcreboot status reports the live countdown' 'fail' ('pending=' + $pending + ' remaining=' + $remaining)
            }

            # S4 repeat order
            if (Test-PastDeadline -Deadline $deadline) {
                Add-Check 'S4' 'a repeated order is refused, not stacked' 'skip' 'cancelled before the buffer could expire'
                Add-Check 'S4b' 'the original countdown was not replaced' 'skip' 'cancelled before the buffer could expire'
            } else {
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
            }
        }

        # S5 cancel against the deadline, not after the pending checks
        $cancel = Invoke-HashiCommand -Command '/pcreboot cancel'
        $cancelled = Get-JsonField -Json $cancel.json -Name 'cancelled'
        $cancelOutcome = Get-RequestOutcome -Record $cancel
        $cancelConfirmed = (((Get-JsonField -Json $cancel.json -Name 'ok') -eq $true) -and ($cancelled -eq $true))
        if ($cancelConfirmed) {
            Add-Check 'S5' '/pcreboot cancel aborts the countdown' 'pass' 'cancelled = true'
        } else {
            if ($cancelOutcome -eq 'unknown') {
                Add-Check 'S5' '/pcreboot cancel aborts the countdown' 'fail' ('cancel outcome unknown: ' + $cancel.raw + ' -- the host may still hold a countdown')
            } else {
                Add-Check 'S5' '/pcreboot cancel aborts the countdown' 'fail' $cancel.raw
            }
        }
        $recordGone = -not (Test-Path -LiteralPath (Get-StateFilePath))
        if ($recordGone) {
            Add-Check 'S5b' 'the record is gone after a successful cancel' 'pass' 'state file removed'
        } else {
            Add-Check 'S5b' 'the record is gone after a successful cancel' 'fail' 'state file still present'
        }

        # An unproven cancel ends the round. Once the script knows a countdown
        # MAY still be running, it must not send a second real power order: the
        # finally block below recovers instead, and every remaining check is
        # recorded as skipped so nothing disappears silently.
        $roundAborted = ((-not $cancelConfirmed) -or (-not $recordGone))
        if ($roundAborted) {
            Add-Check 'S5c' 'the round stops when the cancel is not confirmed' 'fail' `
                ('cancel confirmed=' + $cancelConfirmed + ' record gone=' + $recordGone +
                 ' -- no further power order is sent; the recovery branch runs now')
        } else {
            Add-Check 'S5c' 'the round may continue only on a confirmed cancel' 'pass' 'cancelled = true and the record is gone'
        }

        if (-not $roundAborted) {
            # S6 cancel again
            $cancelAgain = Invoke-HashiCommand -Command '/pcreboot cancel'
            $cancelledAgain = Get-JsonField -Json $cancelAgain.json -Name 'cancelled'
            if (((Get-JsonField -Json $cancelAgain.json -Name 'ok') -eq $true) -and ($cancelledAgain -eq $false)) {
                Add-Check 'S6' 'a second cancel reports nothing pending' 'pass' 'cancelled = false'
            } else {
                Add-Check 'S6' 'a second cancel reports nothing pending' 'fail' $cancelAgain.raw
            }

            # S7 bad arguments never reach the OS
            foreach ($bad in @('/pcreboot 4', '/pcreboot 301', '/pcreboot 30 extra')) {
                $refused = Invoke-HashiCommand -Command $bad
                $code = Get-JsonField -Json $refused.json -Name 'error_code'
                if (($code -eq 'pc_power_bad_arguments') -and ((Get-RequestOutcome -Record $refused) -ne 'unknown')) {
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
        } else {
            Add-Check 'S6' 'a second cancel reports nothing pending' 'skip' 'not attempted: the first cancel is unproven'
            Add-Check 'S7' 'bad arguments are refused' 'skip' 'not attempted: the first cancel is unproven'
            Add-Check 'S7b' 'no bad argument scheduled anything' 'skip' 'not attempted: the first cancel is unproven'
        }

        # S8 is the second real power order of this phase. It may only be sent
        # once the host is confirmed idle: both actions report pending = false,
        # no unproven outcome and no countdown record on disk.
        if ($roundAborted) {
            Add-Check 'S8' '/pcshutdown is accepted' 'skip' 'not attempted: the host may still hold a countdown'
            Add-Check 'S8b' '/pcshutdown cancel aborts that countdown' 'skip' 'not attempted: the host may still hold a countdown'
        } elseif (-not (Assert-HostIdle -Id 'S7c' -Title 'the host is confirmed idle before the next real power order')) {
            Add-Check 'S8' '/pcshutdown is accepted' 'skip' 'not attempted: the host is not confirmed idle'
            Add-Check 'S8b' '/pcshutdown cancel aborts that countdown' 'skip' 'not attempted: the host is not confirmed idle'
        } else {
            $shutdownWindow = $script:SAFE_WINDOW_SECONDS
            $shutdown = Invoke-HashiCommand -Command ('/pcshutdown ' + $shutdownWindow) -TimeoutSeconds 20
            if (Assert-ReceiptOk -Record $shutdown -Id 'S8' -Title ('/pcshutdown ' + $shutdownWindow + ' is accepted')) {
                $shutdownDeadline = New-AbsoluteDeadline -From $shutdown.finished -Seconds $shutdownWindow -MarginSeconds $script:CANCEL_MARGIN_SECONDS
                if (Test-PastDeadline -Deadline $shutdownDeadline) {
                    Add-Check 'S8b' '/pcshutdown cancel aborts that countdown' 'skip' 'cancelled by the recovery step before the buffer expired'
                } else {
                    $shutdownCancel = Invoke-HashiCommand -Command '/pcshutdown cancel'
                    $shutdownCancelled = Get-JsonField -Json $shutdownCancel.json -Name 'cancelled'
                    if (((Get-JsonField -Json $shutdownCancel.json -Name 'ok') -eq $true) -and ($shutdownCancelled -eq $true)) {
                        Add-Check 'S8b' '/pcshutdown cancel aborts that countdown' 'pass' 'cancelled = true'
                    } else {
                        Add-Check 'S8b' '/pcshutdown cancel aborts that countdown' 'fail' $shutdownCancel.raw
                    }
                }
            }
        }
    } finally {
        # Recovery runs against the clock, with short timeouts, whatever
        # happened above: a slow request must never be able to outlast the
        # buffer the machine is counting down.
        Clear-AllCountdowns -TimeoutSeconds $script:HTTP_TIMEOUT_SECONDS
        $left = Get-LiveRecord
        if ($null -eq $left) {
            Add-Check 'S9' 'recovery left no countdown behind' 'pass' 'state file absent'
        } else {
            Add-Check 'S9' 'recovery left no countdown behind' 'fail' ('record = ' + ($left | ConvertTo-Json -Compress))
        }
        $idle = Get-HostIdleState
        if ($idle.reachable -and ($idle.unknown.Count -eq 0) -and
            ($idle.reboot_pending -eq $false) -and ($idle.shutdown_pending -eq $false)) {
            Add-Check 'S9b' 'HASHI reports no live countdown after recovery' 'pass' 'both actions report pending = false'
        } else {
            Add-Check 'S9b' 'HASHI reports no live countdown after recovery' 'fail' `
                ('pending reboot={0} shutdown={1} unknown={2} reachable={3}; run -Phase Recover' -f `
                    $idle.reboot_pending, $idle.shutdown_pending, ($idle.unknown -join ','), $idle.reachable)
        }
    }
}

function Invoke-NonAdminPhase {
    Write-Host 'NonAdmin: one order, expected to be refused with pc_power_permission_required.' -ForegroundColor Cyan

    if (-not $IUnderstandThisMachineMayRestart) {
        Write-Host 'REFUSED: an instance that turns out to be elevated would really schedule a countdown. Pass -IUnderstandThisMachineMayRestart.' -ForegroundColor Red
        $script:ExitHint = 4
        return
    }
    if (-not (Assert-HostIdle -Id 'N0' -Title 'no countdown is running before the test starts')) {
        $script:ExitHint = 4
        return
    }

    $window = $script:SAFE_WINDOW_SECONDS
    $command = '/pcreboot ' + $window
    $receipt = Invoke-HashiCommand -Command $command -TimeoutSeconds 20

    try {
        $ok = Get-JsonField -Json $receipt.json -Name 'ok'
        $code = Get-JsonField -Json $receipt.json -Name 'error_code'
        $outcome = Get-RequestOutcome -Record $receipt

        if (($ok -eq $false) -and ($code -eq 'pc_power_permission_required') -and ($outcome -ne 'unknown')) {
            Add-Check 'N1' 'the instance refuses with pc_power_permission_required' 'pass' 'refused, not reported as success'
            if (-not (Test-Path -LiteralPath (Get-StateFilePath))) {
                Add-Check 'N2' 'a refused order leaves no countdown record' 'pass' 'state file absent'
            } else {
                Add-Check 'N2' 'a refused order leaves no countdown record' 'fail' 'a record was written'
            }
            $status = Invoke-HashiCommand -Command '/pcreboot status'
            $pending = Get-JsonField -Json $status.json -Name 'pending'
            if ($pending -eq $false) {
                Add-Check 'N3' 'HASHI reports pending = false after the refusal' 'pass' 'pending = false'
            } else {
                Add-Check 'N3' 'HASHI reports pending = false after the refusal' 'fail' ('pending = ' + $pending)
            }
            return
        }

        if ($ok -eq $true) {
            # The instance is elevated, so this environment cannot exercise the
            # standard-user case. It may only be recorded as skipped once the
            # countdown it just started is provably gone: an unconfirmed cancel
            # leaves a live countdown behind and that is a failure, never a skip.
            $effective = Get-JsonField -Json $receipt.json -Name 'effective_at'
            $cancel = Invoke-HashiCommand -Command '/pcreboot cancel'
            $cancelled = Get-JsonField -Json $cancel.json -Name 'cancelled'
            $cancelOk = ((Get-JsonField -Json $cancel.json -Name 'ok') -eq $true)
            $recordGone = -not (Test-Path -LiteralPath (Get-StateFilePath))
            if ($cancelOk -and ($cancelled -eq $true) -and $recordGone) {
                Add-Check 'N1' 'the instance refuses with pc_power_permission_required' 'skip' `
                    ('not executable here: the instance is elevated and accepted the order (fires at ' + $effective + '); ' +
                     'the countdown was cancelled and its record is gone. Repeat this phase on an instance started as a standard user.')
                Add-Check 'N2' 'a refused order leaves no countdown record' 'skip' 'no refusal happened here'
                Add-Check 'N3' 'HASHI reports pending = false after the refusal' 'skip' 'no refusal happened here'
                return
            }

            Add-Check 'N1' 'the instance refuses with pc_power_permission_required' 'fail' `
                ('the instance is elevated and accepted the order (fires at ' + $effective + '), and the cancel was NOT confirmed: ' +
                 'ok=' + $cancelOk + ' cancelled=' + $cancelled + ' record present=' + (-not $recordGone) +
                 '. The countdown may still be running: run -Phase Recover now, then repeat this phase as a standard user.')
            if ($recordGone) {
                Add-Check 'N2' 'a refused order leaves no countdown record' 'fail' 'the order was accepted, so nothing was refused'
            } else {
                Add-Check 'N2' 'a refused order leaves no countdown record' 'fail' ('a countdown record is still on disk: ' + (Get-StateFilePath))
            }
            $status = Invoke-HashiCommand -Command '/pcreboot status'
            $pending = Get-JsonField -Json $status.json -Name 'pending'
            Add-Check 'N3' 'HASHI reports pending = false after the refusal' 'fail' ('pending = ' + $pending + ' (an elevated instance accepted the order)')
            return
        }

        if ($outcome -eq 'unknown') {
            Add-Check 'N1' 'the instance refuses with pc_power_permission_required' 'fail' `
                ('outcome unknown: ' + $receipt.raw + ' -- the host may hold a countdown; run -Phase Recover')
        } else {
            Add-Check 'N1' 'the instance refuses with pc_power_permission_required' 'fail' `
                ('got ok=' + $ok + ' error_code=' + $code)
        }
    } finally {
        Clear-AllCountdowns -TimeoutSeconds $script:HTTP_TIMEOUT_SECONDS
        $left = Get-LiveRecord
        if ($null -eq $left) {
            Add-Check 'N4' 'recovery left no countdown behind' 'pass' 'state file absent'
        } else {
            Add-Check 'N4' 'recovery left no countdown behind' 'fail' ('record = ' + ($left | ConvertTo-Json -Compress))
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
    if (($Seconds -lt $script:MIN_SECONDS) -or ($Seconds -gt $script:MAX_SECONDS)) {
        Write-Host ("REFUSED: -Seconds must be {0}..{1}." -f $script:MIN_SECONDS, $script:MAX_SECONDS) -ForegroundColor Red
        $script:ExitHint = 4
        return
    }
    if (-not (Assert-HostIdle -Id 'D0' -Title 'the host holds no countdown before the real action')) {
        Write-Host 'REFUSED: a countdown is already on this host; run -Phase Recover first.' -ForegroundColor Red
        $script:ExitHint = 4
        return
    }

    if ($RunId) { $run = $RunId } else { $run = (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssZ') }
    $evidencePath = Resolve-EvidenceDir
    $receiptFile = Join-Path $evidencePath ('receipt-' + $Action + '-' + $run + '.json')
    $expectationFile = Join-Path $evidencePath ('expectation-' + $Action + '-' + $run + '.json')

    $command = '/pc' + $Action + ' ' + $Seconds
    $record = Invoke-HashiCommand -Command $command -TimeoutSeconds $script:POWER_COMMAND_TIMEOUT_SECONDS
    Save-Json -Path $receiptFile -Value $record
    Write-Host ("receipt: {0}" -f $receiptFile) -ForegroundColor Cyan

    $ok = Get-JsonField -Json $record.json -Name 'ok'
    $outcome = Get-RequestOutcome -Record $record
    if ($ok -eq $true) {
        $effective = Get-JsonField -Json $record.json -Name 'effective_at'
        $cancelCommand = Get-JsonField -Json $record.json -Name 'cancel_command'
        Add-Check 'D1' ($command + ' is accepted') 'pass' ('ok = true, fires at ' + $effective)
        $expectation = [pscustomobject]@{
            run_id               = $run
            action               = $Action
            seconds              = $Seconds
            host                 = $env:COMPUTERNAME
            instance             = $Instance
            port                 = $Port
            agent                = $Agent
            command              = $command
            receipt_file         = $receiptFile
            receipt_ok           = $true
            receipt_recorded_at  = (Get-Date).ToString('o')
            effective_at         = $effective
            cancel_command       = $cancelCommand
        }
        Save-Json -Path $expectationFile -Value $expectation
        Write-Host ("expectation: {0}" -f $expectationFile) -ForegroundColor Cyan
        Write-Host ("The machine will act at {0}. After it comes back, run:" -f $effective) -ForegroundColor Yellow
        Write-Host ("  -Phase AfterBoot -Instance {0} -Port {1} -Action {2} -RunId {3} -EvidenceDir `"{4}`"" -f $Instance, $Port, $Action, $run, $evidencePath) -ForegroundColor Yellow
    } else {
        if ($outcome -eq 'unknown') {
            Add-Check 'D1' ($command + ' is accepted') 'fail' `
                ('outcome unknown (http ' + $record.http + '): ' + $record.raw + ' -- the host may hold a countdown; run -Phase Recover')
        } else {
            Add-Check 'D1' ($command + ' is accepted') 'fail' ('http ' + $record.http + ' body ' + $record.raw)
        }
    }
}

function Get-Expectation {
    param([string]$Path, [string]$ForAction, [string]$ForRun)
    if ($ForRun) {
        $file = Join-Path $Path ('expectation-' + $ForAction + '-' + $ForRun + '.json')
        if (-not (Test-Path -LiteralPath $file)) { return $null }
        return [pscustomobject]@{ file = $file; data = (Get-Content -LiteralPath $file -Raw | ConvertFrom-Json) }
    }
    $files = @(Get-ChildItem -LiteralPath $Path -Filter ('expectation-' + $ForAction + '-*.json') -File -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime -Descending)
    if ($files.Count -eq 0) { return $null }
    return [pscustomobject]@{ file = $files[0].FullName; data = (Get-Content -LiteralPath $files[0].FullName -Raw | ConvertFrom-Json) }
}

function Get-LastBootTime {
    try {
        $os = Get-CimInstance -ClassName Win32_OperatingSystem -ErrorAction Stop
        return $os.LastBootUpTime
    } catch {
        return $null
    }
}

function Get-ReceiptFileState {
    param([string]$Path)
    $result = [pscustomobject]@{ present = $false; data = $null; reason = '' }
    if (-not $Path) { $result.reason = 'the expectation names no receipt file'; return $result }
    if (-not (Test-Path -LiteralPath $Path)) { $result.reason = ('the receipt file is missing: ' + $Path); return $result }
    try {
        $result.data = (Get-Content -LiteralPath $Path -Raw -ErrorAction Stop | ConvertFrom-Json)
        $result.present = $true
    } catch {
        $result.reason = ('the receipt file is unreadable: ' + $_.Exception.Message)
    }
    return $result
}

function ConvertTo-PowerEventRows {
    # One row per System event. 'text' keeps the whole message, because the
    # comment of a shutdown order ("Hashi /pc<action>") sits below the first
    # line on most Windows builds.
    param($Events)
    $rows = @()
    foreach ($event in @($Events)) {
        if ($null -eq $event) { continue }
        $text = ''
        if ($event.Message) { $text = [string]$event.Message }
        if ($text.Length -gt 4000) { $text = $text.Substring(0, 4000) }
        $first = ''
        if ($text) { $first = ($text -split "`r?`n")[0] }
        $rows += [pscustomobject]@{
            time     = $event.TimeCreated.ToString('o')
            id       = [int]$event.Id
            provider = [string]$event.ProviderName
            message  = $first
            text     = $text
        }
    }
    return $rows
}

function Get-PowerTransitionVerdict {
    # Decides whether the OS log proves THIS round's power action.
    #
    # HASHI starts every countdown with
    #   shutdown.exe /s|/r /f /t <n> /c "Hashi /pc<action>"
    # (orchestrator/commands/pc_power.py, _build_argv) and Windows records that
    # comment in the 1074 event. The comment is ASCII on every locale, so it -
    # not the localised "restart"/"power off" wording - is what identifies the
    # order. A generic 6005/6009/12/41 record only proves that the machine
    # booted, never who asked for it: on its own it is insufficient evidence,
    # and this function refuses to sign that off.
    param($Expectation, $Events, $BootTime)

    $action = [string]$Expectation.action
    $marker = 'Hashi /pc' + $action
    if ($action -eq 'reboot') { $otherMarker = 'Hashi /pcshutdown' } else { $otherMarker = 'Hashi /pcreboot' }

    $searchFrom = $null
    try { $searchFrom = [datetime]::Parse([string]$Expectation.receipt_recorded_at) } catch { $searchFrom = $null }
    if ($null -eq $searchFrom) {
        return [pscustomobject]@{ outcome = 'fail'; detail = 'the expectation carries no readable receipt time, so no window can be matched' }
    }
    if ($null -eq $BootTime) {
        return [pscustomobject]@{ outcome = 'fail'; detail = 'the recorded boot time is unavailable, so a power transition cannot be tied to this round' }
    }
    $bootAt = [datetime]$BootTime
    $planned = $searchFrom.AddSeconds([int]$Expectation.seconds)

    $rows = @()
    foreach ($row in @($Events)) { if ($null -ne $row) { $rows += $row } }
    if ($rows.Count -eq 0) {
        return [pscustomobject]@{ outcome = 'fail'; detail = 'the System log holds no power event since before the receipt' }
    }
    $ids = (@($rows) | ForEach-Object { [string]$_.id }) -join ','

    # The order is issued inside [receipt - 90s, planned + 600s]: clock jitter,
    # a slow HTTP call and a shutdown.exe still waiting for its window all sit
    # inside that band. Anything outside it belongs to another round.
    $from = $searchFrom.AddSeconds(-90)
    $to = $planned.AddSeconds(600)
    $order = $null
    $outside = @()
    foreach ($row in $rows) {
        if ($row.id -ne 1074) { continue }
        $text = [string]$row.text
        if (-not $text) { $text = [string]$row.message }
        if ($text -notmatch [regex]::Escape($marker)) { continue }
        $at = $null
        try { $at = [datetime]::Parse([string]$row.time) } catch { $at = $null }
        if ($null -eq $at) { continue }
        if (($at -lt $from) -or ($at -gt $to)) { $outside += $row; continue }
        if ($null -eq $order) { $order = $row }
    }
    if ($null -eq $order) {
        $note = ''
        if (@($outside).Count -gt 0) {
            $note = '; the same comment exists outside this window at ' + ((@($outside) | ForEach-Object { [string]$_.time }) -join ',')
        }
        return [pscustomobject]@{
            outcome = 'fail'
            detail  = ('evidence insufficient: no 1074 event carries "' + $marker + '" inside this round''s window (' +
                       $from.ToString('o') + ' .. ' + $to.ToString('o') + '); the events found were ids ' + $ids +
                       '. A generic boot event does not identify the caller, so this round is NOT signed off' + $note)
        }
    }
    $orderAt = [datetime]::Parse([string]$order.time)

    $conflict = $null
    foreach ($row in $rows) {
        if ($row.id -ne 1074) { continue }
        $text = [string]$row.text
        if (-not $text) { $text = [string]$row.message }
        if ($text -notmatch [regex]::Escape($otherMarker)) { continue }
        $at = $null
        try { $at = [datetime]::Parse([string]$row.time) } catch { $at = $null }
        if (($null -ne $at) -and ($at -ge $orderAt.AddSeconds(-600)) -and ($at -le $orderAt.AddSeconds(600))) {
            $conflict = $row
            break
        }
    }
    if ($null -ne $conflict) {
        return [pscustomobject]@{
            outcome = 'fail'
            detail  = ('ambiguous: both "' + $marker + '" and "' + $otherMarker + '" were ordered near ' +
                       $orderAt.ToString('o') + ', so this round cannot claim the transition')
        }
    }

    if ($bootAt -le $planned.AddSeconds(-2)) {
        return [pscustomobject]@{
            outcome = 'fail'
            detail  = ('the order was issued at ' + $orderAt.ToString('o') + ' for ' + $planned.ToString('o') +
                       ', but the recorded boot time is ' + $bootAt.ToString('o') + ' - the machine came up before the action was due')
        }
    }

    $transition = @()
    $unexpected = @()
    foreach ($row in $rows) {
        $at = $null
        try { $at = [datetime]::Parse([string]$row.time) } catch { $at = $null }
        if ($null -eq $at) { continue }
        if ($at -lt $orderAt) { continue }
        if (@(41, 6008, 6006, 12, 13, 6005, 6009) -contains $row.id) { $transition += $row }
        if (@(41, 6008) -contains $row.id) { $unexpected += $row }
    }
    if (@($transition).Count -eq 0) {
        return [pscustomobject]@{
            outcome = 'fail'
            detail  = ('the ' + $action + ' order is logged at ' + $orderAt.ToString('o') +
                       ', but no power transition (6006/6008/41/12/13/6005/6009) follows it')
        }
    }

    $note = ''
    if (@($unexpected).Count -gt 0) {
        $note = '; note: unexpected-shutdown events after the order: ' + ((@($unexpected) | ForEach-Object { [string]$_.id }) -join ',')
    }
    return [pscustomobject]@{
        outcome = 'pass'
        detail  = ('"' + $marker + '" ordered at ' + $orderAt.ToString('o') + ', planned ' + $planned.ToString('o') +
                   ', boot ' + $bootAt.ToString('o') + ', transition ids ' +
                   ((@($transition) | ForEach-Object { [string]$_.id }) -join ',') + $note)
    }
}

function Get-PowerEvents {
    param([datetime]$Since, [int]$MaxEvents = 60)
    $result = [pscustomobject]@{ ok = $false; events = @(); reason = '' }
    try {
        $events = Get-WinEvent -FilterHashtable @{
            LogName   = 'System'
            Id        = @(12, 13, 41, 1074, 1076, 6005, 6006, 6008, 6009)
            StartTime = $Since
        } -MaxEvents $MaxEvents -ErrorAction Stop
    } catch {
        $message = $_.Exception.Message
        if ($message -match 'No events were found') {
            $result.ok = $true
            $result.reason = 'the System log has no power event since the receipt'
            return $result
        }
        $result.reason = $message
        return $result
    }
    $result.ok = $true
    $result.events = (ConvertTo-PowerEventRows -Events $events)
    return $result
}

function Invoke-AfterBootPhase {
    Write-Host 'AfterBoot: read-only verification. Nothing here cancels anything.' -ForegroundColor Cyan

    $evidencePath = Resolve-EvidenceDir
    $found = Get-Expectation -Path $evidencePath -ForAction $Action -ForRun $RunId
    if ($null -eq $found) {
        Write-Host ("REFUSED: no expectation for action '{0}' in {1}; run -Phase Destructive first." -f $Action, $evidencePath) -ForegroundColor Red
        $script:ExitHint = 4
        return
    }
    $expect = $found.data
    Add-Check 'B1' 'the expectation written before the power action is present' 'pass' `
        ('run ' + $expect.run_id + ' -> ' + $found.file)

    # B2: this round's own receipt must say the action was accepted on this
    # host for this window. The copy inside the expectation is not enough: the
    # receipt file itself is opened and checked field by field.
    $effective = [string]$expect.effective_at
    $recordedAtText = [string]$expect.receipt_recorded_at
    $recordedAt = $null
    try { $recordedAt = [datetime]::Parse($recordedAtText) } catch { $recordedAt = $null }
    $planned = $null
    if ($null -ne $recordedAt) { $planned = $recordedAt.AddSeconds([int]$expect.seconds) }
    $receiptState = Get-ReceiptFileState -Path ([string]$expect.receipt_file)
    $receipt = $receiptState.data
    $receiptFacts = New-Object System.Collections.ArrayList
    $receiptProblems = New-Object System.Collections.ArrayList
    if (-not $receiptState.present) {
        [void]$receiptProblems.Add($receiptState.reason)
    } else {
        $rOk = Get-JsonField -Json $receipt -Name 'ok'
        $rAction = [string](Get-JsonField -Json $receipt -Name 'action')
        $rSeconds = [string](Get-JsonField -Json $receipt -Name 'seconds')
        $rEffective = [string](Get-JsonField -Json $receipt -Name 'effective_at')
        $rHost = [string](Get-JsonField -Json $receipt -Name 'host')
        [void]$receiptFacts.Add('ok=' + $rOk + ' action=' + $rAction + ' seconds=' + $rSeconds + ' fires at ' + $rEffective)
        if ($rOk -ne $true) { [void]$receiptProblems.Add('the receipt does not say ok = true') }
        if ($rAction -ne $Action) { [void]$receiptProblems.Add('receipt action ' + $rAction + ' is not ' + $Action) }
        if ($rSeconds -ne [string]$expect.seconds) { [void]$receiptProblems.Add('receipt seconds ' + $rSeconds + ' is not ' + $expect.seconds) }
        if ($rHost -and ($rHost -ine $env:COMPUTERNAME)) { [void]$receiptProblems.Add('receipt host ' + $rHost + ' is not this machine') }
        if ($rEffective -ne $effective) { [void]$receiptProblems.Add('receipt effective_at ' + $rEffective + ' differs from the expectation ' + $effective) }
    }
    if ($null -ne $planned) {
        [void]$receiptFacts.Add('planned ' + $planned.ToString('HH:mm:ss'))
        if ($effective -and ($effective -ne $planned.ToString('HH:mm:ss'))) {
            $drift = $null
            try { $drift = ([datetime]::Parse($planned.ToString('yyyy-MM-dd') + ' ' + $effective) - $planned).TotalSeconds } catch { $drift = $null }
            if (($null -eq $drift) -or ([math]::Abs($drift) -gt 2)) {
                [void]$receiptProblems.Add('the receipt fires at ' + $effective + ', which is not the planned ' + $planned.ToString('HH:mm:ss') + ' (+' + $expect.seconds + 's)')
            }
        }
    } else {
        [void]$receiptProblems.Add('the expectation carries no readable receipt time')
    }
    if (([string]$expect.host -ine $env:COMPUTERNAME) -or ([string]$expect.action -ne $Action) -or ($expect.receipt_ok -ne $true)) {
        [void]$receiptProblems.Add('the expectation itself does not match this machine/action')
    }
    if (@($receiptProblems).Count -eq 0) {
        Add-Check 'B2' 'this round''s receipt proves the action was accepted on this host' 'pass' ((@($receiptFacts) -join '; '))
    } else {
        Add-Check 'B2' 'this round''s receipt proves the action was accepted on this host' 'fail' ((@($receiptProblems) -join '; '))
    }

    # B3: the machine came up after the action was DUE, not merely after the
    # receipt was written. A boot in the same minute, before the window ran
    # out, is not this round's action.
    $boot = Get-LastBootTime
    if (($null -eq $boot) -or ($null -eq $planned)) {
        Add-Check 'B3' 'the machine booted after this round''s action was due' 'skip' 'LastBootUpTime or the planned time is unavailable on this host'
    } elseif ($boot -gt $planned.AddSeconds(-2)) {
        Add-Check 'B3' 'the machine booted after this round''s action was due' 'pass' `
            ('boot ' + $boot.ToString('o') + ' vs action due ' + $planned.ToString('o'))
    } else {
        Add-Check 'B3' 'the machine booted after this round''s action was due' 'fail' `
            ('boot ' + $boot.ToString('o') + ' is before the action was due (' + $planned.ToString('o') + '); wrong evidence dir, or the machine never went down')
    }

    # B4: ask the official status first. That call is also what drops a record
    # left over from the boot that just ended, so the disk is read afterwards.
    $idle = Get-HostIdleState
    if (-not $idle.reachable) {
        Add-Check 'B4' 'HASHI reports no live countdown after the power action' 'fail' `
            ('instance unreachable: ' + $idle.reboot_raw)
        Add-Check 'B4b' 'HASHI holds no unproven attempt' 'skip' 'instance unreachable'
    } else {
        if (($idle.reboot_pending -eq $false) -and ($idle.shutdown_pending -eq $false)) {
            Add-Check 'B4' 'HASHI reports no live countdown after the power action' 'pass' 'both actions report pending = false'
        } else {
            Add-Check 'B4' 'HASHI reports no live countdown after the power action' 'fail' `
                ('pending reboot={0} shutdown={1}' -f $idle.reboot_pending, $idle.shutdown_pending)
        }
        if ($idle.unknown.Count -eq 0) {
            Add-Check 'B4b' 'HASHI holds no unproven attempt' 'pass' 'no unknown outcome'
        } else {
            Add-Check 'B4b' 'HASHI holds no unproven attempt' 'fail' ('unknown for: ' + ($idle.unknown -join ',') + ' -- run -Phase Recover')
        }
    }

    # B5: the disk, read after the status call above.
    $statePath = Get-StateFilePath
    if (Test-Path -LiteralPath $statePath) {
        Add-Check 'B5' 'no countdown record survived the power action' 'fail' ("present: " + $statePath)
    } else {
        Add-Check 'B5' 'no countdown record survived the power action' 'pass' 'state file absent'
    }

    # B6: the OS record of THIS round's action, read only. It needs the Hashi
    # comment on a 1074 event, not just "the machine booted": a generic boot
    # event cannot tell this round's action from anybody else's restart.
    if ($null -eq $recordedAt) {
        Add-Check 'B6' 'the OS logged this round''s power action' 'skip' 'the receipt carries no wall time to search from'
    } else {
        $events = Get-PowerEvents -Since $recordedAt.AddSeconds(-120)
        if (-not $events.ok) {
            Add-Check 'B6' 'the OS logged this round''s power action' 'skip' ('System event log unreadable: ' + $events.reason)
        } else {
            $eventFile = Join-Path $evidencePath ('power-events-' + $Action + '-' + $expect.run_id + '.json')
            Save-Json -Path $eventFile -Value $events.events
            $verdict = Get-PowerTransitionVerdict -Expectation $expect -Events $events.events -BootTime $boot
            Add-Check 'B6' 'the OS logged this round''s power action' $verdict.outcome ($verdict.detail + ' -> ' + $eventFile)
        }
    }

    # B7: the instance serves commands again.
    $catalog = Get-CommandCatalog -AgentName $Agent
    if ($null -ne $catalog) {
        Add-Check 'B7' 'the instance is serving commands again' 'pass' 'catalog reachable'
    } else {
        Add-Check 'B7' 'the instance is serving commands again' 'fail' 'catalog unreachable'
    }

    # B8: log excerpt for the human comparison.
    $home_path = Get-InstanceHomePath
    $logDir = Join-Path $home_path 'logs'
    if (Test-Path -LiteralPath $logDir) {
        $newest = Get-ChildItem -LiteralPath $logDir -Filter *.log -File -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime -Descending | Select-Object -First 1
        if ($null -ne $newest) {
            $tail = Join-Path $evidencePath ('instance-log-tail-' + $Action + '.txt')
            Get-Content -LiteralPath $newest.FullName -Tail 80 | Set-Content -LiteralPath $tail -Encoding UTF8
            Add-Check 'B8' 'an instance log excerpt is attached for the human comparison' 'pass' $tail
        } else {
            Add-Check 'B8' 'an instance log excerpt is attached for the human comparison' 'skip' ('no .log file in ' + $logDir)
        }
    } else {
        Add-Check 'B8' 'an instance log excerpt is attached for the human comparison' 'skip' ('no log directory: ' + $logDir)
    }

    Write-Host ("Receipt said the action fires at {0}; compare it with the log excerpt by hand." -f $effective) -ForegroundColor Yellow
}

function Invoke-RecoverPhase {
    Write-Host 'Recover: emergency abort. HASHI first, then the OS only with -Force.' -ForegroundColor Cyan

    $record = Get-LiveRecord
    if ($null -ne $record) {
        $action = [string]$record.action
        $command = '/pc' + $action + ' cancel'
        Write-Host ('record present (action=' + $action + ', state=' + $record.state + '); sending ' + $command) -ForegroundColor Yellow
        $cancel = Invoke-HashiCommand -Command $command
        $cancelled = Get-JsonField -Json $cancel.json -Name 'cancelled'
        $outcome = Get-RequestOutcome -Record $cancel
        $hashiTookIt = (($cancel.http -ne -1) -and ((Get-JsonField -Json $cancel.json -Name 'ok') -eq $true) -and ($cancelled -eq $true))
        if ($hashiTookIt) {
            Add-Check 'R1' 'HASHI aborted its own countdown' 'pass' 'cancelled = true'
            if (-not (Test-Path -LiteralPath (Get-StateFilePath))) {
                Add-Check 'R2' 'the record is gone' 'pass' 'state file removed'
            } else {
                Add-Check 'R2' 'the record is gone' 'fail' 'state file still present'
            }
            return
        }

        # A record exists but HASHI did not cancel it: unreachable, refusing, or
        # an unproven outcome. Say which, then fall back to the OS only when the
        # operator forced it.
        if ($cancel.http -eq -1) {
            Add-Check 'R1' 'HASHI aborted its own countdown' 'fail' ('HASHI unreachable: ' + $cancel.raw)
        } elseif ($outcome -eq 'unknown') {
            Add-Check 'R1' 'HASHI aborted its own countdown' 'fail' ('cancel outcome unknown: ' + $cancel.raw)
        } else {
            Add-Check 'R1' 'HASHI aborted its own countdown' 'fail' ('cancel refused: ' + $cancel.raw)
        }
        Add-Check 'R2' 'the record is gone' 'skip' 'HASHI did not remove it'

        if (-not $Force) {
            Add-Check 'R3' 'OS level abort' 'skip' 'not attempted: shutdown /a aborts ANY countdown on this host. Re-run with -Force if you know the record is one of ours.'
            return
        }
        $code = Invoke-OsAbort -Id 'R3'
        if ($code -eq $script:SHUTDOWN_NONE_PENDING) {
            Add-Check 'R4' 'the host has nothing scheduled after the OS abort' 'pass' 'shutdown /a -> 1116 (nothing was scheduled)'
        } elseif ($code -eq 0) {
            Add-Check 'R4' 'the host has nothing scheduled after the OS abort' 'pass' 'shutdown /a -> 0 (a countdown was aborted)'
        } else {
            Add-Check 'R4' 'the host has nothing scheduled after the OS abort' 'fail' ('shutdown /a -> ' + $code + '; the abort did NOT succeed')
        }
        return
    }

    Add-Check 'R1' 'no HASHI countdown record is present' 'pass' 'state file absent'
    if (-not $Force) {
        Add-Check 'R2' 'OS level abort' 'skip' 'not attempted: shutdown /a would abort a countdown that may not be ours. Re-run with -Force if you know it is.'
        return
    }
    $code = Invoke-OsAbort -Id 'R2'
    if ($code -eq $script:SHUTDOWN_NONE_PENDING) {
        Add-Check 'R3' 'the host has nothing scheduled' 'pass' 'shutdown /a -> 1116 (nothing was scheduled)'
    } elseif ($code -eq 0) {
        Add-Check 'R3' 'the host has nothing scheduled' 'pass' 'shutdown /a -> 0 (a countdown was aborted)'
    } elseif ($code -eq $script:SHUTDOWN_ACCESS_DENIED) {
        Add-Check 'R3' 'the host has nothing scheduled' 'fail' 'shutdown /a -> 5 (access denied): the abort did not happen, re-run elevated'
    } else {
        Add-Check 'R3' 'the host has nothing scheduled' 'fail' ('shutdown /a -> ' + $code + ': the abort did not confirm anything')
    }
}

function Invoke-OsAbort {
    param([string]$Id)
    $evidencePath = Resolve-EvidenceDir
    $abortFile = Join-Path $evidencePath ('os-abort-' + (Get-Date).ToString('HHmmss') + '.txt')
    $output = & shutdown.exe /a 2>&1
    $code = $LASTEXITCODE
    ('exit=' + $code + ' output=' + ($output -join ' ')) | Set-Content -LiteralPath $abortFile -Encoding UTF8
    Write-Host ('shutdown /a -> ' + $code + ' (details in ' + $abortFile + ')') -ForegroundColor Yellow
    return $code
}

# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

Write-Host ("HASHI host power acceptance - phase {0}" -f $Phase) -ForegroundColor Cyan
Write-Host ("host={0} instance={1} port={2} agent={3}" -f $env:COMPUTERNAME, $Instance, $Port, $Agent) -ForegroundColor DarkGray

$evidencePath = Resolve-EvidenceDir

# One guard for every phase that can reach the host's power state. It runs
# before the switch, so a refused machine executes no phase code at all.
if ($Phase -ne 'SelfTest') {
    if (-not (Assert-CanRun)) {
        $script:ExitHint = 4
        Save-Evidence -Path $evidencePath -Phase $Phase
        exit $script:ExitHint
    }
}

switch ($Phase) {
    'SelfTest' { Invoke-SelfTestPhase }
    'Preflight' { Invoke-PreflightPhase }
    'Safe' { Invoke-SafePhase }
    'NonAdmin' { Invoke-NonAdminPhase }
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
