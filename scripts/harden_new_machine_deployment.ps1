<#
.SYNOPSIS
    New-machine deployment hardening for HASHI, Workbench v2, Hashi Compute and SOK.

.DESCRIPTION
    Encodes the first-deploy pitfalls so neither an operator nor an Agent has to
    remember them.

      firewall   Windows Firewall gives an explicit Block precedence over Allow, and
                 Windows auto-creates Private inbound Block rules for python.exe and
                 node.exe on first launch. The plan deletes those Block rules FIRST
                 and only then adds the allow rules (TCP 8766 HASHI Remote, TCP 18800
                 Workbench API, ICMPv4 echo) for the Private,Domain profiles. Dry run
                 by default; -Apply performs the change and refuses when the active
                 network profile is not Private.

      autostart  Task Scheduler AtLogOn definitions: HASHI runs Highest, Workbench v2,
                 Hashi Compute, HLI Host and SOK run Limited, run time is unlimited,
                 battery starts are allowed, MultipleInstances is IgnoreNew, and the
                 action is a cmd /c wrapper that redirects with ">> log 2>&1". A
                 wrapper pairing ErrorActionPreference=Stop with "*>>" kills Node and
                 Python on the first stderr line, so it is rejected by the plan.

      verify     End-to-end acceptance: a real HTTP 200 from /health (a TCP handshake
                 is not evidence), the Workbench connection contract fields, and a scan
                 for firewall rules that still block the ports. Exit 0 = every check
                 passed, 1 = a check ran and was judged wrong, 2 = nothing failed but
                 the machine could not supply the evidence.

.PARAMETER NetshTextFile
    Test hook: read netsh output from this file instead of querying the host.

.PARAMETER NetworkCategory
    Test hook: the active network profile category. The live value comes from
    Get-NetConnectionProfile when this parameter is not supplied.
#>
[CmdletBinding()]
param(
    [ValidateSet('firewall','autostart','verify')]
    [string]$Action = 'firewall',
    [switch]$Apply,
    [switch]$Json,
    [string]$NetshTextFile,
    [string]$NetworkCategory,
    [string]$BaseUrl = 'http://127.0.0.1:8766',
    [string]$ApiBaseUrl = 'http://127.0.0.1:18800',
    [string]$LogPath,
    [string]$LogDir = 'logs'
)

$ErrorActionPreference = 'Continue'

$FirewallAllow = @(
    [pscustomobject]@{ Name = 'HASHI Remote 8766';         Protocol = 'TCP';          LocalPort = '8766';  Profiles = 'Private,Domain' }
    [pscustomobject]@{ Name = 'HASHI Workbench API 18800'; Protocol = 'TCP';          LocalPort = '18800'; Profiles = 'Private,Domain' }
    [pscustomobject]@{ Name = 'HASHI LAN ICMPv4 Echo';     Protocol = 'ICMPv4:8,Any'; LocalPort = 'Any';   Profiles = 'Private,Domain' }
)

$AutostartTiers = [ordered]@{
    'HASHI'         = 'Highest'
    'Workbench v2'  = 'Limited'
    'Hashi Compute' = 'Limited'
    'HLI Host'      = 'Limited'
    'SOK'           = 'Limited'
}

function Get-NetshRuleBlocks {
    param([string[]]$Lines)
    $blocks = New-Object System.Collections.ArrayList
    $current = @{}
    foreach ($line in (@($Lines) + @('')))
    {
        if ([string]::IsNullOrWhiteSpace($line))
        {
            if ($current.Count -gt 0) { [void]$blocks.Add($current); $current = @{} }
            continue
        }
        if ($line -match '^-{3,}') { continue }
        if ($line -match '^(.+?):\s*(.*)$') { $current[$Matches[1].Trim()] = $Matches[2].Trim() }
    }
    return $blocks
}

function Test-ConflictingBlockRule {
    param($Rule)
    if ($Rule['Enabled'] -ne 'Yes') { return $false }
    if ($Rule['Action'] -ne 'Block') { return $false }
    if ($Rule['Direction'] -ne 'In') { return $false }
    $profiles = [string]$Rule['Profiles']
    if (-not ($profiles -match 'Private' -or $profiles -match 'Any')) { return $false }
    if ([string]$Rule['Program'] -match '(python|node)\.exe') { return $true }
    $port = [string]$Rule['LocalPort']
    if ($port -eq 'Any') { return $true }
    foreach ($wanted in @('8766','18800'))
    {
        if ($port -match "(^|,)\s*$wanted(\s*,|$)") { return $true }
    }
    if ([string]$Rule['Protocol'] -match 'ICMP') { return $true }
    return $false
}
function Get-ActiveNetworkCategory {
    if ($NetworkCategory) { return $NetworkCategory }
    try {
        $profile = Get-NetConnectionProfile -ErrorAction Stop | Select-Object -First 1
        return [string]$profile.NetworkCategory
    } catch { return 'Unknown' }
}

function Get-FirewallPlan {
    $category = Get-ActiveNetworkCategory
    if ($NetshTextFile) {
        $lines = @(Get-Content -LiteralPath $NetshTextFile)
    } else {
        $lines = @(& netsh advfirewall firewall show rule name=all dir=in verbose)
    }
    $deletes = New-Object System.Collections.ArrayList
    foreach ($rule in (Get-NetshRuleBlocks -Lines $lines))
    {
        if (Test-ConflictingBlockRule -Rule $rule)
        {
            $name = [string]$rule['Rule Name']
            if ($name -and -not $deletes.Contains($name)) { [void]$deletes.Add($name) }
        }
    }
    return [pscustomobject]@{
        action              = 'firewall'
        apply               = [bool]$Apply
        network_category    = $category
        network_category_ok = ($category -eq 'Private')
        order               = @('deletes','adds')
        deletes             = @($deletes)
        adds                = @($FirewallAllow)
        operator_step       = 'Set-NetConnectionProfile -NetworkCategory Private'
        note                = 'Windows auto-creates Private inbound Block rules for python.exe and node.exe; an explicit Block wins over Allow, so they are deleted before the allow rules are added.'
    }
}

function Get-AutostartPlan {
    $tasks = New-Object System.Collections.ArrayList
    foreach ($name in $AutostartTiers.Keys)
    {
        $level = $AutostartTiers[$name]
        $slug = (($name -replace '[^A-Za-z0-9]+','-').Trim('-')).ToLowerInvariant()
        $logFile = Join-Path $LogDir ($slug + '.out.log')
        $wrapper = 'cmd /c "' + '<command>' + ' >> "' + $logFile + '" 2>&1"'
        [void]$tasks.Add([pscustomobject]@{
            name                        = $name
            task_name                   = 'HASHI-' + $slug
            run_level                   = $level
            trigger                     = 'AtLogOn'
            execution_time_limit        = 0
            multiple_instances          = 'IgnoreNew'
            disallow_start_if_batteries = $false
            stop_if_going_on_batteries  = $false
            wrapper                     = $wrapper
        })
    }
    return [pscustomobject]@{
        action           = 'autostart'
        apply            = [bool]$Apply
        tasks            = @($tasks)
        wrapper_contract = 'cmd /c "<command> >> "<log>" 2>&1"'
        rejected        = 'ErrorActionPreference=Stop combined with *>> (kills Node/Python on the first stderr line)'
    }
}function Invoke-Verify {
    $checks = New-Object System.Collections.ArrayList

    try {
        $resp = Invoke-WebRequest -Uri ($BaseUrl.TrimEnd('/') + '/health') -UseBasicParsing -TimeoutSec 5 -ErrorAction Stop
        $code = [int]$resp.StatusCode
        if ($code -eq 200) { [void]$checks.Add([pscustomobject]@{ name='health_http_200'; status='pass'; detail=('HTTP ' + $code) }) }
        else { [void]$checks.Add([pscustomobject]@{ name='health_http_200'; status='fail'; detail=('HTTP ' + $code) }) }
    } catch {
        [void]$checks.Add([pscustomobject]@{ name='health_http_200'; status='not_verified'; detail=$_.Exception.Message })
    }

    try {
        $body = Invoke-RestMethod -Uri ($ApiBaseUrl.TrimEnd('/') + '/api/hashi/connections') -TimeoutSec 5 -ErrorAction Stop
        $missing = @()
        foreach ($key in @('mode','remote_authenticated','gateway_authenticated','workbench_online'))
        {
            if ($null -eq $body.$key) { $missing += $key }
        }
        if ($missing.Count -gt 0) {
            [void]$checks.Add([pscustomobject]@{ name='workbench_connection_contract'; status='not_verified'; detail=('missing fields: ' + ($missing -join ', ')) })
        } elseif ($body.mode -ne 'connected' -or $body.remote_authenticated -ne $true -or $body.gateway_authenticated -ne $true -or $body.workbench_online -ne $true) {
            [void]$checks.Add([pscustomobject]@{ name='workbench_connection_contract'; status='fail'; detail=('mode=' + $body.mode + ' remote_authenticated=' + $body.remote_authenticated + ' gateway_authenticated=' + $body.gateway_authenticated + ' workbench_online=' + $body.workbench_online) })
        } else {
            [void]$checks.Add([pscustomobject]@{ name='workbench_connection_contract'; status='pass'; detail='mode=connected, authenticated on both hops, workbench online' })
        }
    } catch {
        [void]$checks.Add([pscustomobject]@{ name='workbench_connection_contract'; status='not_verified'; detail=$_.Exception.Message })
    }

    $firewall = Get-FirewallPlan
    if (-not $firewall.network_category_ok) {
        [void]$checks.Add([pscustomobject]@{ name='network_profile_private'; status='fail'; detail=('active profile is ' + $firewall.network_category + '; run ' + $firewall.operator_step) })
    } else {
        [void]$checks.Add([pscustomobject]@{ name='network_profile_private'; status='pass'; detail='Private' })
    }
    if ($firewall.deletes.Count -gt 0) {
        [void]$checks.Add([pscustomobject]@{ name='firewall_no_conflicting_block'; status='fail'; detail=('still blocked by: ' + ($firewall.deletes -join ', ')) })
    } else {
        [void]$checks.Add([pscustomobject]@{ name='firewall_no_conflicting_block'; status='pass'; detail='no Private inbound Block rule covering python/node/8766/18800' })
    }

    if ($LogPath -and (Test-Path -LiteralPath $LogPath)) {
        $hits = @(Select-String -LiteralPath $LogPath -Pattern 'remote_connection_fai' -SimpleMatch -ErrorAction SilentlyContinue)
        if ($hits.Count -gt 0) {
            [void]$checks.Add([pscustomobject]@{ name='workbench_log_clean'; status='fail'; detail=($hits.Count.ToString() + ' remote_connection_fail line(s)') })
        } else {
            [void]$checks.Add([pscustomobject]@{ name='workbench_log_clean'; status='pass'; detail='no remote_connection_fail lines' })
        }
    }

    $failed = @($checks | Where-Object { $_.status -eq 'fail' })
    $unverified = @($checks | Where-Object { $_.status -eq 'not_verified' })
    $exitCode = 0
    if ($failed.Count -gt 0) { $exitCode = 1 } elseif ($unverified.Count -gt 0) { $exitCode = 2 }
    return [pscustomobject]@{ action='verify'; checks=@($checks); exit_code=$exitCode; base_url=$BaseUrl; api_base_url=$ApiBaseUrl }
}

switch ($Action) {
    'firewall' {
        $plan = Get-FirewallPlan
        if ($Apply) {
            if (-not $plan.network_category_ok) {
                throw ('refusing to apply: active network profile is ' + $plan.network_category + '; run ' + $plan.operator_step)
            }
            foreach ($name in $plan.deletes) { Remove-NetFirewallRule -DisplayName $name -ErrorAction Stop }
            foreach ($rule in $FirewallAllow) {
                $splat = @{ DisplayName = $rule.Name; Direction = 'Inbound'; Action = 'Allow'; Profile = @('Private','Domain'); Protocol = $rule.Protocol }
                if ($rule.LocalPort -ne 'Any') { $splat['LocalPort'] = $rule.LocalPort }
                New-NetFirewallRule @splat -ErrorAction Stop | Out-Null
            }
            $plan = $plan | Add-Member -NotePropertyName applied -NotePropertyValue $true -PassThru
        }
        if ($Json) { $plan | ConvertTo-Json -Depth 6 } else { $plan | Format-List }
        break
    }
    'autostart' {
        $plan = Get-AutostartPlan
        if ($Apply) {
            $userId = [string]$env:USERDOMAIN + '\' + [string]$env:USERNAME
            foreach ($task in $plan.tasks) {
                $logFile = Join-Path $LogDir ($task.task_name + '.out.log')
                $argument = '/c ""<command> >> ""' + $logFile + '"" 2>&1""'
                $taskAction = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument $argument
                $taskTrigger = New-ScheduledTaskTrigger -AtLogOn
                $taskPrincipal = New-ScheduledTaskPrincipal -UserId $userId -LogonType Interactive -RunLevel $task.run_level
                $taskSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero)
                Register-ScheduledTask -TaskName $task.task_name -Action $taskAction -Trigger $taskTrigger -Principal $taskPrincipal -Settings $taskSettings -Force | Out-Null
            }
            $plan = $plan | Add-Member -NotePropertyName applied -NotePropertyValue $true -PassThru
        }
        if ($Json) { $plan | ConvertTo-Json -Depth 6 } else { $plan | Format-List }
        break
    }
    'verify' {
        $result = Invoke-Verify
        if ($Json) { $result | ConvertTo-Json -Depth 6 } else { $result.checks | Format-Table -AutoSize }
        exit $result.exit_code
    }
}