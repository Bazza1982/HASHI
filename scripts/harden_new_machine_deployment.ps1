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
    [string]$WorkbenchApiUrl = 'http://127.0.0.1:3001',
    [string]$LogPath,
    [string]$LogDir = 'logs',
    [string]$CodeRoot,
    [string]$CommandsFile,
    [string]$ApiToken,
    [string]$WorkbenchUrl = 'http://127.0.0.1:5176/',
    [string]$PeerBaseUrl,
    [string]$PeerApiToken,
    [string]$PeerAgentUrl,
    [string]$PeerReceiptFile,
    [string[]]$InterpreterPaths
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

function Test-OwnPortBlockRule {
    # A Block we may delete: it names one of the ports this deployment serves, so it is unambiguously ours.
    param($Rule)
    if ($Rule['Enabled'] -ne 'Yes') { return $false }
    if ($Rule['Action'] -ne 'Block') { return $false }
    if ($Rule['Direction'] -ne 'In') { return $false }
    # A UDP rule that happens to name 8766 belongs to some other service; a rule whose protocol cannot be
    # read has an unknown scope. Both are kept and reported instead of being deleted.
    if ([string]$Rule['Protocol'] -ne 'TCP') { return $false }
    $profiles = [string]$Rule['Profiles']
    if (-not ($profiles -match 'Private' -or $profiles -match 'Any')) { return $false }
    # A rule scoped to one program belongs to that program: an interpreter under -CodeRoot is flipped
    # (Windows re-creates its Block), anyone else's is kept and reported. Only an unscoped port rule is
    # ours to delete; the port alone never proves ownership when a program filter names another binary.
    if (Get-RuleProgramPath -Rule $Rule) { return $false }
    if (Test-RuleAddressScoped -Rule $Rule) { return $false }
    $port = [string]$Rule['LocalPort']
    if (-not $port -or $port -eq 'Any') { return $false }
    foreach ($wanted in @('8766','18800'))
    {
        if ($port -match "(^|,)\s*$wanted(\s*,|$)") { return $true }
    }
    return $false
}

function Get-RuleProgramPath {
    param($Rule)
    $program = [string]$Rule['Program']
    if (-not $program) { return '' }
    # "Any"/"*" is a universal filter, not a program scope: treat it as unscoped so a universal
    # Block on our port is handled like any other port-level Block instead of vanishing into ignored.
    if ($program -eq 'Any' -or $program -eq '*') { return '' }
    if ($program -match '^%(.+)%\\(.+)$') { return ($program -replace '^%(.+)%\\(.+)$', '') }
    return $program
}

function Test-RuleAddressScoped {
    param($Rule)
    # A rule that limits the remote hosts or the local address it applies to was authored for that scope;
    # naming one of our ports does not prove it is ours to delete, so it is kept and reported.
    $remote = [string]$Rule['RemoteIP']
    if (-not $remote) { $remote = [string]$Rule['RemoteAddress'] }
    if (-not $remote) { $remote = 'Any' }
    if ($remote -and (-not ($remote -eq 'Any' -or $remote -eq '*'))) { return $true }
    $local = [string]$Rule['LocalIP']
    if (-not $local) { $local = [string]$Rule['LocalAddress'] }
    if (-not $local) { return $false }
    return (-not ($local -eq 'Any' -or $local -eq '*'))
}

function Resolve-LogDirectory {
    # One absolute log directory for the plan, the directory creation and the scheduled-task
    # argument: a relative -LogDir resolved twice against different working directories diverges.
    param([string]$Path, [string]$Base)
    if (-not $Path) { return '' }
    if ([System.IO.Path]::IsPathRooted($Path)) { return $Path }
    $root = if ($Base) { $Base } else { (Get-Location).Path }
    return (Join-Path $root $Path)
}

function Test-ProgramBlockRule {
    # Windows re-creates its own Private inbound Block for python.exe / node.exe after a reboot, so a
    # program-level requirement must be met by flipping that rule to Allow (by its unique Name), not by
    # deleting it. Only interpreters under -CodeRoot are touched; an unrelated install is reported instead.
    param($Rule)
    if ($Rule['Enabled'] -ne 'Yes') { return $false }
    if ($Rule['Action'] -ne 'Block') { return $false }
    if ($Rule['Direction'] -ne 'In') { return $false }
    $profiles = [string]$Rule['Profiles']
    if (-not ($profiles -match 'Private' -or $profiles -match 'Any')) { return $false }
    $port = [string]$Rule['LocalPort']
    if ($port -and $port -ne 'Any') { return $false }
    $program = Get-RuleProgramPath -Rule $Rule
    if (-not ($program -match '(python|node)\.exe$')) { return $false }
    # The delete path already refuses a rule whose address scope names a particular peer; the flip path
    # has to hold the same line, or a Block that only covers one remote address is counted as satisfied.
    return [pscustomobject]@{
        program       = $program
        in_scope      = (Test-ProgramInScope -Program $program)
        address_scoped = (Test-RuleAddressScoped -Rule $Rule)
    }
}

function Test-ProgramInScope {
    param([string]$Program)
    if (-not $CodeRoot) { return $false }
    if (-not $Program) { return $false }
    $root = ''
    $full = ''
    try { $root = [System.IO.Path]::GetFullPath($CodeRoot).TrimEnd('\') } catch { return $false }
    try { $full = [System.IO.Path]::GetFullPath($Program) } catch { return $false }
    # Compare the normalised paths on a separator boundary: C:\Fixture\HASHI-other\node.exe is not the
    # interpreter under -CodeRoot C:\Fixture\HASHI, and a relative or malformed path proves nothing.
    return ($full.StartsWith($root + '\', [System.StringComparison]::OrdinalIgnoreCase))
}
function Get-ActiveNetworkCategory {
    if ($NetworkCategory) { return $NetworkCategory }
    try {
        $profile = Get-NetConnectionProfile -ErrorAction Stop | Select-Object -First 1
        return [string]$profile.NetworkCategory
    } catch { return 'Unknown' }
}

function Get-InterpreterList {
    # Interpreters this deployment actually runs: explicit -InterpreterPaths plus every program named by
    # -CommandsFile. Only paths that exist and live under -CodeRoot become program-level Allow rules.
    $found = New-Object System.Collections.ArrayList
    foreach ($path in @($InterpreterPaths)) {
        if ($path -and -not $found.Contains($path)) { [void]$found.Add($path) }
    }
    foreach ($command in @((Get-AutostartCommands).Values)) {
        $resolved = Resolve-AutostartProgram -Command $command
        if ($resolved -and $resolved.full -and -not $found.Contains($resolved.full)) { [void]$found.Add($resolved.full) }
    }
    return @($found)
}

function Test-ProgramAllowRule {
    # An existing Allow replaces the plan only when it really admits this program inbound on a profile
    # that covers Private, and is enabled: a Public-only Allow left the Private listener blocked.
    param($Rule, [string]$Program)
    if ([string]$Rule['Enabled'] -ne 'Yes') { return $false }
    if ([string]$Rule['Action'] -ne 'Allow') { return $false }
    if ([string]$Rule['Direction'] -ne 'In') { return $false }
    if ((Get-RuleProgramPath -Rule $Rule) -ne $Program) { return $false }
    $profiles = [string]$Rule['Profiles']
    if (-not ($profiles -match 'Private' -or $profiles -match 'Any')) { return $false }
    $protocol = [string]$Rule['Protocol']
    if ($protocol -and $protocol -ne 'TCP' -and $protocol -ne 'Any') { return $false }
    $port = [string]$Rule['LocalPort']
    if ($port -and $port -ne 'Any') {
        $covers = $false
        foreach ($wanted in @('8766','18800')) { if ($port -match "(^|,)\s*$wanted(\s*,|$)") { $covers = $true } }
        if (-not $covers) { return $false }
    }
    return $true
}

function Get-ProgramAllowPlan {
    # Card requirement: when no program-level rule exists for a deployment interpreter, create one. Windows
    # re-creates its own Block for python.exe/node.exe after a reboot, so an existing Block is flipped to
    # Allow by its unique Name instead (handled by the flips list); here we only add what is missing.
    param($Rules)
    $allows = New-Object System.Collections.ArrayList
    foreach ($program in (Get-InterpreterList)) {
        if (-not (Test-ProgramInScope -Program $program)) { continue }
        if (-not (Test-Path -LiteralPath $program -PathType Leaf)) { continue }
        $seen = $false
        foreach ($rule in @($Rules)) {
            if (Test-ProgramAllowRule -Rule $rule -Program $program) { $seen = $true; break }
        }
        if (-not $seen) {
            [void]$allows.Add([pscustomobject]@{
                display_name = 'HASHI interpreter ' + [System.IO.Path]::GetFileName($program) + ' (' + $program + ')'
                program      = $program
                profiles     = 'Private,Domain'
            })
        }
    }
    return @($allows)
}

function Get-FirewallPlan {
    $category = Get-ActiveNetworkCategory
    if ($NetshTextFile) {
        $lines = @(Get-Content -LiteralPath $NetshTextFile)
    } else {
        $lines = @(& netsh advfirewall firewall show rule name=all dir=in verbose)
    }
    $deletes = New-Object System.Collections.ArrayList
    $flips = New-Object System.Collections.ArrayList
    $ignored = New-Object System.Collections.ArrayList
    $unclear = New-Object System.Collections.ArrayList
    $allRules = @(Get-NetshRuleBlocks -Lines $lines)
    foreach ($rule in $allRules)
    {
        $name = [string]$rule['Rule Name']
        if (Test-OwnPortBlockRule -Rule $rule)
        {
            if ($name -and -not $deletes.Contains($name)) { [void]$deletes.Add($name) }
            continue
        }
        $programBlock = Test-ProgramBlockRule -Rule $rule
        if ($programBlock)
        {
            if ($programBlock.address_scoped -and $name) { [void]$unclear.Add([pscustomobject]@{ name = $name; reason = 'address scope not proven (address-scoped Block on our interpreter)' }) }
            elseif ($programBlock.in_scope -and $name -and -not $flips.Contains($name)) { [void]$flips.Add($name) }
            elseif ($name) { [void]$ignored.Add([pscustomobject]@{ name = $name; program = $programBlock.program; reason = 'interpreter outside -CodeRoot' }) }
        }
        elseif ($name -and ([string]$rule['Action']) -eq 'Block' -and ([string]$rule['Direction']) -eq 'In')
        {
            # Kept and reported, never deleted or flipped: a Block that names our ports under a protocol we
            # do not serve, or a python/node program we cannot attribute, has an unclear scope.
            $rulePort = [string]$rule['LocalPort']
            $namesOurPort = $rulePort -and ($rulePort -match '(^|,)\s*(8766|18800)(\s*,|$)')
            $ruleProgram = Get-RuleProgramPath -Rule $rule
            $ruleProfiles = [string]$rule['Profiles']
            $inPrivateScope = ($ruleProfiles -match 'Private' -or $ruleProfiles -match 'Any')
            if ($inPrivateScope -and $namesOurPort -and (-not $ruleProgram) -and ([string]$rule['Protocol'] -eq 'TCP')) {
            [void]$unclear.Add([pscustomobject]@{ name = $name; reason = 'address-scoped Block on our port; ownership not proven' })
            } elseif ($inPrivateScope -and ($namesOurPort -or ($ruleProgram -match '(python|node)\.exe$'))) {
                [void]$ignored.Add([pscustomobject]@{ name = $name; program = $ruleProgram; reason = 'scope unclear (protocol or ownership not proven)' })
            }
        }
    }
    $programAllows = Get-ProgramAllowPlan -Rules $allRules
    return [pscustomobject]@{
        action              = 'firewall'
        apply               = [bool]$Apply
        network_category    = $category
        network_category_ok = ($category -eq 'Private')
        order               = @('deletes','adds')
        deletes             = @($deletes)
        flips               = @($flips)
        ignored_blocks      = @($ignored)
        unclear_blocks      = @($unclear)
        code_root           = $CodeRoot
        adds                = @($FirewallAllow)
        program_allows      = @($programAllows)
        interpreter_paths   = @(Get-InterpreterList)
        operator_step       = 'Set-NetConnectionProfile -NetworkCategory Private'
        note                = 'Only Block rules that name port 8766/18800 are deleted; Windows own program-level python/node Blocks are flipped to Allow by Name (they come back after a reboot, deleting them is undone) and only when their interpreter lives under -CodeRoot. Every other Block rule is left untouched and listed in ignored_blocks; an unscoped TCP Block on our ports that is limited to specific remote hosts stays in unclear_blocks because its ownership is not proven.'
    }
}

function Get-AutostartWorkDir {
    # The precheck and the registered task must resolve relative commands against the same directory,
    # otherwise a dry-run reports configured for a file the task cannot find at run time.
    if ($CodeRoot) { return $CodeRoot }
    return (Get-Location).Path
}

function Resolve-AutostartProgram {
    # A tier is only 'configured' when its command starts with a program that actually exists; a command
    # pointing at a missing program used to report configured: true and then register a dead task.
    param([string]$Command, [string]$BaseDirectory)
    if (-not $Command) { return [pscustomobject]@{ program = ''; full = ''; ok = $false; reason = 'no command configured' } }
    $trimmed = $Command.Trim()
    $program = $trimmed
    if ($trimmed.StartsWith('"')) {
        $end = $trimmed.IndexOf('"', 1)
        if ($end -gt 1) { $program = $trimmed.Substring(1, $end - 1) }
    } else {
        $space = $trimmed.IndexOf(' ')
        if ($space -gt 0) { $program = $trimmed.Substring(0, $space) }
    }
    $rest = ''
    if ($trimmed.StartsWith('"')) { if ($end -gt 1) { $rest = $trimmed.Substring($end + 1) } }
    elseif ($trimmed.IndexOf(' ') -gt 0) { $rest = $trimmed.Substring($trimmed.IndexOf(' ')) }
    if ($BaseDirectory -and -not [System.IO.Path]::IsPathRooted($program)) { $program = Join-Path $BaseDirectory $program }
    $full = ''
    try { $full = [System.IO.Path]::GetFullPath($program) } catch { return [pscustomobject]@{ program = $program; full = ''; ok = $false; reason = 'command does not start with a resolvable program path' } }
    if (-not (Test-Path -LiteralPath $full -PathType Leaf)) { return [pscustomobject]@{ program = $program; full = $full; ok = $false; reason = ('program not found: ' + $full) } }
    return [pscustomobject]@{ program = $program; full = $full; rest = $rest; ok = $true; reason = '' }
}

function Get-AutostartCommands {
    if (-not $CommandsFile) { return @{} }
    if (-not (Test-Path -LiteralPath $CommandsFile)) { throw ('commands file not found: ' + $CommandsFile) }
    $raw = Get-Content -LiteralPath $CommandsFile -Raw -Encoding UTF8
    $obj = $raw | ConvertFrom-Json
    $map = @{}
    foreach ($p in $obj.PSObject.Properties) {
        $value = [string]$p.Value
        if ($value -and $value -notmatch '<command>') { $map[$p.Name] = $value }
    }
    return $map
}

function Get-AutostartPlan {
    $tasks = New-Object System.Collections.ArrayList
    $commands = Get-AutostartCommands
    $workDir = Get-AutostartWorkDir
    foreach ($name in $AutostartTiers.Keys)
    {
        $level = $AutostartTiers[$name]
        $slug = (($name -replace '[^A-Za-z0-9]+','-').Trim('-')).ToLowerInvariant()
        $logDirResolved = Resolve-LogDirectory -Path $LogDir -Base $workDir
        $logFile = Join-Path $logDirResolved ($slug + '.out.log')
        $command = $commands[$name]
        $resolved = Resolve-AutostartProgram -Command $command -BaseDirectory $workDir
        $entry = if ($resolved.ok) { '"' + $resolved.full + '"' + $resolved.rest } else { $command }
        $wrapper = if ($command) { 'cmd /c "' + $entry + ' >> "' + $logFile + '" 2>&1"' } else { $null }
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
            wrapper_command             = $entry
            program                     = if ($resolved) { $resolved.full } else { '' }
            working_directory           = $workDir
            problem                     = if ($resolved) { $resolved.reason } else { 'no command configured for this tier' }
            configured                  = [bool]($resolved -and $resolved.ok)
        })
    }
    return [pscustomobject]@{
        action           = 'autostart'
        apply            = [bool]$Apply
        tasks            = @($tasks)
        commands_file    = $CommandsFile
        wrapper_contract = 'cmd /c "<resolved command> >> "<log>" 2>&1" (a tier without a command in -CommandsFile is unconfigured and never registered)'
        unconfigured     = @($tasks | Where-Object { -not $_.configured } | ForEach-Object { $_.name })
        rejected        = 'ErrorActionPreference=Stop combined with *>> (kills Node/Python on the first stderr line)'
    }
}

function Invoke-Verify {
    $checks = New-Object System.Collections.ArrayList

    try {
        $resp = Invoke-WebRequest -Uri ($BaseUrl.TrimEnd('/') + '/health') -UseBasicParsing -TimeoutSec 5 -ErrorAction Stop
        $code = [int]$resp.StatusCode
        if ($code -eq 200) { [void]$checks.Add([pscustomobject]@{ name='health_http_200'; status='pass'; detail=('HTTP ' + $code) }) }
        else { [void]$checks.Add([pscustomobject]@{ name='health_http_200'; status='fail'; detail=('HTTP ' + $code) }) }
    } catch {
        $status = $null
        try { if ($_.Exception.Response) { $status = [int]$_.Exception.Response.StatusCode } } catch { $status = $null }
        if ($status -and $status -ge 400) {
            [void]$checks.Add([pscustomobject]@{ name='health_http_200'; status='fail'; detail=('HTTP ' + $status) })
        } else {
            [void]$checks.Add([pscustomobject]@{ name='health_http_200'; status='not_verified'; detail=$_.Exception.Message })
        }
    }

    try {
        $body = Invoke-RestMethod -Uri ($WorkbenchApiUrl.TrimEnd('/') + '/api/hashi/connections') -TimeoutSec 5 -ErrorAction Stop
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
    $residualBlockRules = @(@($firewall.deletes) + @($firewall.flips))
    if ($residualBlockRules.Count -gt 0) {
        [void]$checks.Add([pscustomobject]@{ name='firewall_no_conflicting_block'; status='fail'; detail=('still blocked by: ' + ($residualBlockRules -join ', ')) })
    } else {
        [void]$checks.Add([pscustomobject]@{ name='firewall_no_conflicting_block'; status='pass'; detail='no Private inbound Block rule covers 8766/18800 and no in-scope python/node Block is left' })
        if (@($firewall.unclear_blocks).Count -gt 0) {
        [void]$checks.Add([pscustomobject]@{ name='firewall_unclear_block'; status='not_verified'; detail=('kept, ownership unclear: ' + ((@($firewall.unclear_blocks) | ForEach-Object { $_.name }) -join ', ')) })
        }
    }

    # Log evidence is required: an absent -LogPath, or a path that does not exist, must not read as a pass.
    if (-not $LogPath) {
        [void]$checks.Add([pscustomobject]@{ name='workbench_log_clean'; status='not_verified'; detail='no -LogPath given; pass the Workbench log to prove no remote_connection_fail lines' })
    } elseif (-not (Test-Path -LiteralPath $LogPath)) {
        [void]$checks.Add([pscustomobject]@{ name='workbench_log_clean'; status='fail'; detail=('log not found: ' + $LogPath) })
    } else {
        $hits = @(Select-String -LiteralPath $LogPath -Pattern 'remote_connection_fai' -SimpleMatch -ErrorAction SilentlyContinue)
        if ($hits.Count -gt 0) {
            [void]$checks.Add([pscustomobject]@{ name='workbench_log_clean'; status='fail'; detail=($hits.Count.ToString() + ' remote_connection_fail line(s)') })
        } else {
            [void]$checks.Add([pscustomobject]@{ name='workbench_log_clean'; status='pass'; detail='no remote_connection_fail lines' })
        }
    }

    # Workbench API as its own hop, with the agent list the checklist requires.
    if (-not $ApiToken) {
        [void]$checks.Add([pscustomobject]@{ name='api_agents_list'; status='not_verified'; detail='no -ApiToken given; the agent list needs the TokenVault bearer' })
    } else {
        try {
            $agents = Invoke-RestMethod -Uri ($ApiBaseUrl.TrimEnd('/') + '/api/agents') -Headers @{ Authorization = ('Bearer ' + $ApiToken) } -TimeoutSec 5 -ErrorAction Stop
            # @({}) is one element, so an empty object used to read as "1 agent(s)"; require a real list.
            $rawAgents = $null
            if ($agents -is [System.Array]) { $rawAgents = $agents }
            elseif ($null -ne $agents -and $agents.PSObject.Properties.Name -contains 'agents') { $rawAgents = $agents.agents }
            $count = 0
            if ($rawAgents -is [System.Array]) { $count = @($rawAgents | Where-Object { $null -ne $_ }).Count }
            elseif ($null -ne $rawAgents -and $rawAgents -isnot [string] -and $rawAgents.PSObject.Properties.Name.Count -gt 0) { $count = 1 }
            if ($count -gt 0) { [void]$checks.Add([pscustomobject]@{ name='api_agents_list'; status='pass'; detail=($count.ToString() + ' agent(s)') }) }
            else { [void]$checks.Add([pscustomobject]@{ name='api_agents_list'; status='fail'; detail='agent list is empty' }) }
        } catch {
            $status = $null
            try { if ($_.Exception.Response) { $status = [int]$_.Exception.Response.StatusCode } } catch { $status = $null }
            if ($status -and $status -ge 400) { [void]$checks.Add([pscustomobject]@{ name='api_agents_list'; status='fail'; detail=('HTTP ' + $status) }) }
            else { [void]$checks.Add([pscustomobject]@{ name='api_agents_list'; status='not_verified'; detail=$_.Exception.Message }) }
        }
    }

    try {
        $homeResponse = Invoke-WebRequest -Uri $WorkbenchUrl -UseBasicParsing -TimeoutSec 5 -ErrorAction Stop
        if ([int]$homeResponse.StatusCode -eq 200) { [void]$checks.Add([pscustomobject]@{ name='workbench_home_5176'; status='pass'; detail='HTTP 200' }) }
        else { [void]$checks.Add([pscustomobject]@{ name='workbench_home_5176'; status='fail'; detail=('HTTP ' + [int]$homeResponse.StatusCode) }) }
    } catch {
        $status = $null
        try { if ($_.Exception.Response) { $status = [int]$_.Exception.Response.StatusCode } } catch { $status = $null }
        if ($status -and $status -ge 400) { [void]$checks.Add([pscustomobject]@{ name='workbench_home_5176'; status='fail'; detail=('HTTP ' + $status) }) }
        else { [void]$checks.Add([pscustomobject]@{ name='workbench_home_5176'; status='not_verified'; detail=$_.Exception.Message }) }
    }

    # Peer evidence is required for a two-way LAN check; silence is not a pass.
    if (-not $PeerBaseUrl) {
        [void]$checks.Add([pscustomobject]@{ name='peer_remote_health'; status='not_verified'; detail='no -PeerBaseUrl given; pass the peer instance URL to prove the reverse direction' })
    } else {
        $peerHost = ''
        try { $peerHost = ([uri]$PeerBaseUrl).Host } catch { $peerHost = '' }
        $selfAddresses = @()
        try { $selfAddresses = @([System.Net.Dns]::GetHostAddresses([System.Net.Dns]::GetHostName()) | ForEach-Object { $_.IPAddressToString }) } catch { $selfAddresses = @() }
        $peerIsSelf = ($peerHost -in @('127.0.0.1','localhost','::1')) -or ($selfAddresses -contains $peerHost)
        if ($peerIsSelf) {
            $peerId = ''
            # A loopback peer is never evidence of reachability, but its id is still needed to check a
            # receipt against this peer rather than against nothing.
            try {
                $idProbe = Invoke-WebRequest -Uri ($PeerBaseUrl.TrimEnd('/') + '/health') -TimeoutSec 5 -UseBasicParsing
                $idBody = $idProbe.Content | ConvertFrom-Json
                if ($idBody.instance -and $idBody.instance.instance_id) { $peerId = [string]$idBody.instance.instance_id }
                elseif ($idBody.instance_id) { $peerId = [string]$idBody.instance_id }
            } catch { $peerId = '' }
            [void]$checks.Add([pscustomobject]@{ name='peer_remote_health'; status='not_verified'; detail=('peer host ' + $peerHost + ' is this machine; a loopback /health probe proves no reverse LAN direction') })
        } elseif (-not $PeerApiToken) {
            [void]$checks.Add([pscustomobject]@{ name='peer_remote_health'; status='not_verified'; detail='no -PeerApiToken given; /health alone cannot prove an authenticated reverse direction' })
        } else {
        try {
            $peer = Invoke-WebRequest -Uri ($PeerBaseUrl.TrimEnd('/') + '/health') -UseBasicParsing -TimeoutSec 5 -ErrorAction Stop
            $peerId = ''
            # Read the peer id even when the peer is this host: the receipt cannot be checked against a
            # comparator we chose not to read, and loopback still never counts as reachability evidence.
            try {
                $idProbe = Invoke-WebRequest -Uri ($PeerBaseUrl.TrimEnd('/') + '/health') -TimeoutSec 5 -UseBasicParsing
                $idBody = $idProbe.Content | ConvertFrom-Json
                if ($idBody.instance -and $idBody.instance.instance_id) { $peerId = [string]$idBody.instance.instance_id }
                elseif ($idBody.instance_id) { $peerId = [string]$idBody.instance_id }
            } catch { $peerId = '' }
            try { $peerBody = $peer.Content | ConvertFrom-Json } catch { $peerBody = $null }
            if ($peerBody) {
            # The real Remote /health nests its id under instance.instance_id; top-level keys are a fallback.
            if ($peerBody.instance -and $peerBody.instance.instance_id) { $peerId = [string]$peerBody.instance.instance_id }
            if (-not $peerId) { foreach ($key in @('instance_id','hostname','host')) { if ($peerBody.$key) { $peerId = [string]$peerBody.$key; break } } }
            }
            if ([int]$peer.StatusCode -ne 200) { [void]$checks.Add([pscustomobject]@{ name='peer_remote_health'; status='fail'; detail=('HTTP ' + [int]$peer.StatusCode) }) }
            elseif (-not $peerId) { [void]$checks.Add([pscustomobject]@{ name='peer_remote_health'; status='not_verified'; detail='peer answered HTTP 200 without identifying its instance' }) }
            else {
                if (-not $PeerAgentUrl) {
                    [void]$checks.Add([pscustomobject]@{ name='peer_remote_health'; status='not_verified'; detail='no -PeerAgentUrl given; the Agent API is a different endpoint from the Remote URL, so this probe is still one direction' })
                } else {
                    $agentBase = $PeerAgentUrl.TrimEnd('/')
                    $reverse = Invoke-RestMethod -Uri ($agentBase + '/api/agents') -Headers @{ Authorization = ('Bearer ' + $PeerApiToken) } -TimeoutSec 5 -ErrorAction Stop
                    $agentList = @()
                    if ($reverse -is [System.Array]) { $agentList = @($reverse) } elseif ($reverse.agents) { $agentList = @($reverse.agents) }
                    if ($agentList.Count -lt 1) {
                        [void]$checks.Add([pscustomobject]@{ name='peer_agent_api'; status='fail'; detail='the peer agent endpoint answered but returned no agent list' })
                    } else {
                        [void]$checks.Add([pscustomobject]@{ name='peer_agent_api'; status='pass'; detail=('HTTP 200 from peer ' + $peerId + ' with ' + $agentList.Count + ' agents; same direction as the health probe') })
                    }
                }
            }
        } catch {
            $status = $null
            try { if ($_.Exception.Response) { $status = [int]$_.Exception.Response.StatusCode } } catch { $status = $null }
            if ($status -and $status -ge 400) { [void]$checks.Add([pscustomobject]@{ name='peer_remote_health'; status='fail'; detail=('HTTP ' + $status) }) }
            else { [void]$checks.Add([pscustomobject]@{ name='peer_remote_health'; status='not_verified'; detail=$_.Exception.Message }) }
        }
        }
    }

    # A probe from this host to the peer is one direction only; proof that the peer reaches back has to
    # come from the peer itself. Without that receipt the reverse direction stays unverified.
    if (-not $PeerReceiptFile) {
        [void]$checks.Add([pscustomobject]@{ name='peer_reverse_receipt'; status='not_verified'; detail='no -PeerReceiptFile given; the peer must report reaching this instance' })
    } else {
        try {
            $receipt = Get-Content -LiteralPath $PeerReceiptFile -Raw -Encoding UTF8 | ConvertFrom-Json
            $reached = [string]$receipt.reached_instance
            $selfId = ''
            try {
            $healthBody = Invoke-RestMethod -Uri ($BaseUrl.TrimEnd('/') + '/health') -TimeoutSec 5
            $selfId = ''
            if ($healthBody.instance -and $healthBody.instance.instance_id) { $selfId = [string]$healthBody.instance.instance_id }
            elseif ($healthBody.instance_id) { $selfId = [string]$healthBody.instance_id }
            } catch { $selfId = '' }
            if (-not $reached) {
                [void]$checks.Add([pscustomobject]@{ name='peer_reverse_receipt'; status='fail'; detail='receipt does not name the instance the peer reached' })
            } elseif (-not $selfId) {
                [void]$checks.Add([pscustomobject]@{ name='peer_reverse_receipt'; status='not_verified'; detail='could not read this instance id to compare the receipt against' })
            } elseif ($reached -ne $selfId) {
                [void]$checks.Add([pscustomobject]@{ name='peer_reverse_receipt'; status='fail'; detail=('receipt names ' + $reached + ' but this instance is ' + $selfId) })
            } else {
                # Strict boolean only: a string "true" or 1 from a hand-written receipt must not count
                # as proof that the peer's reach-back was authenticated.
                $authOk = (($receipt.authenticated -is [bool]) -and $receipt.authenticated) -or (($receipt.auth_ok -is [bool]) -and $receipt.auth_ok) -or (($receipt.reached_authenticated -is [bool]) -and $receipt.reached_authenticated)
                $receiptPeer = [string]$receipt.peer_instance
                if (-not $peerId) {
                [void]$checks.Add([pscustomobject]@{ name='peer_reverse_receipt'; status='not_verified'; detail='the peer id could not be read, so a receipt cannot be attributed to it' })
                } elseif (-not $receiptPeer) {
                [void]$checks.Add([pscustomobject]@{ name='peer_reverse_receipt'; status='fail'; detail='receipt names no peer instance, so it does not prove the current peer reached back' })
                } elseif ($receiptPeer -ne $peerId) {
                [void]$checks.Add([pscustomobject]@{ name='peer_reverse_receipt'; status='fail'; detail=('receipt came from ' + [string]$receipt.peer_instance + ' but the peer is ' + $peerId) })
                } elseif (-not $authOk) {
                [void]$checks.Add([pscustomobject]@{ name='peer_reverse_receipt'; status='fail'; detail='receipt does not record a successful authenticated reach-back' })
                } else {
                [void]$checks.Add([pscustomobject]@{ name='peer_reverse_receipt'; status='pass'; detail=('peer ' + [string]$receipt.peer_instance + ' reported an authenticated reach of ' + $reached) })
                }
            }
        } catch {
            [void]$checks.Add([pscustomobject]@{ name='peer_reverse_receipt'; status='fail'; detail=('receipt unreadable: ' + $_.Exception.Message) })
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
            foreach ($name in $plan.flips) { Set-NetFirewallRule -Name $name -Action Allow -ErrorAction Stop }
            foreach ($name in $plan.deletes) { Remove-NetFirewallRule -DisplayName $name -ErrorAction Stop }
            foreach ($rule in $FirewallAllow) {
                $splat = @{ DisplayName = $rule.Name; Direction = 'Inbound'; Action = 'Allow'; Profile = @('Private','Domain'); Protocol = $rule.Protocol }
                if ($rule.LocalPort -ne 'Any') { $splat['LocalPort'] = $rule.LocalPort }
                New-NetFirewallRule @splat -ErrorAction Stop | Out-Null
            }
            # Program-level Allow for an interpreter that has no rule yet: without it a reboot-created
            # Block cannot be flipped back, and the listener stays unreachable from the LAN.
            foreach ($programRule in @($plan.program_allows)) {
                New-NetFirewallRule -DisplayName $programRule.display_name -Direction Inbound -Action Allow -Profile @('Private','Domain') -Program $programRule.program -ErrorAction Stop | Out-Null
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
            # Validate every entry before registering anything: a per-item throw inside the loop could leave
            # an earlier tier's same-named task already overwritten by -Force.
            $blocked = @($plan.tasks | Where-Object { -not $_.configured })
            if ($blocked.Count -gt 0) {
                $why = @($blocked | ForEach-Object { $_.task_name + ': ' + $_.problem }) -join '; '
                throw ('refusing to register any task; fix every -CommandsFile entry first: ' + $why)
            }
            $workDir = Get-AutostartWorkDir
            $logDirResolved = Resolve-LogDirectory -Path $LogDir -Base $workDir
            if (-not (Test-Path -LiteralPath $logDirResolved)) { New-Item -ItemType Directory -Path $logDirResolved -Force -ErrorAction Stop | Out-Null }
            $workDir = Get-AutostartWorkDir
            $registered = New-Object System.Collections.ArrayList
            foreach ($task in $plan.tasks) {
                $logFile = Join-Path $logDirResolved ($task.task_name + '.out.log')
                try {
                    $argument = '/c ""' + $task.wrapper_command + ' >> ""' + $logFile + '"" 2>&1""'
                    $taskAction = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument $argument -WorkingDirectory $workDir
                    $taskTrigger = New-ScheduledTaskTrigger -AtLogOn
                    $taskPrincipal = New-ScheduledTaskPrincipal -UserId $userId -LogonType Interactive -RunLevel $task.run_level
                    $taskSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero)
                    Register-ScheduledTask -TaskName $task.task_name -Action $taskAction -Trigger $taskTrigger -Principal $taskPrincipal -Settings $taskSettings -Force -ErrorAction Stop | Out-Null
                    [void]$registered.Add([pscustomobject]@{ name = $task.task_name; registered = $true; error = '' })
                } catch {
                    [void]$registered.Add([pscustomobject]@{ name = $task.task_name; registered = $false; error = $_.Exception.Message })
                }
            }
            $failedTasks = @($registered | Where-Object { -not $_.registered })
            $plan = $plan | Add-Member -NotePropertyName registered -NotePropertyValue @($registered) -PassThru
            $plan = $plan | Add-Member -NotePropertyName working_directory -NotePropertyValue $workDir -PassThru
            if ($failedTasks.Count -gt 0) {
                $plan = $plan | Add-Member -NotePropertyName applied -NotePropertyValue $false -PassThru
                throw ('task registration failed: ' + ((@($failedTasks | ForEach-Object { $_.name + ': ' + $_.error })) -join '; '))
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