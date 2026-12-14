# Drive the REAL CLI writer (bin/hashi_remote_ctl.ps1) under concurrent reads.
#
# The point of this probe is that the writer is not a stand-in: the function is
# lifted out of the shipped script with the AST, so the swap path under test is
# the one an operator actually runs. The reader follows the same contract as
# ``remote.api.firewall_policy.read_policy`` (3 attempts, 20 ms apart) because
# that is the reader the product ships; a bare ReadAllText would report a window
# the product never observes.
param(
    [string]$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path,
    [int]$Writes = 60,
    [int]$GapMs = 10
)

$ErrorActionPreference = 'Stop'

$script = Join-Path $RepoRoot 'bin/hashi_remote_ctl.ps1'
if (-not (Test-Path -LiteralPath $script)) { throw "missing CLI script: $script" }
$ast = [System.Management.Automation.Language.Parser]::ParseFile($script, [ref]$null, [ref]$null)
$fn = $ast.FindAll(
    { param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Set-RemoteDeclaredFirewallPolicy' },
    $true
) | Select-Object -First 1
if (-not $fn) { throw 'Set-RemoteDeclaredFirewallPolicy is missing from the CLI' }
. ([ScriptBlock]::Create($fn.Extent.Text))

$root = Join-Path ([IO.Path]::GetTempPath()) ("hashi-cli-writer-" + [Guid]::NewGuid().ToString('N'))
$policyPath = Join-Path $root 'remote/firewall_policy.json'
$stateDir = Join-Path $root 'state'
New-Item -ItemType Directory -Force -Path (Join-Path $root 'remote'), $stateDir | Out-Null

$stop = Join-Path $stateDir 'stop'
$out = Join-Path $stateDir 'reader.json'

$reader = [PowerShell]::Create()
$null = $reader.AddScript({
    param($Path, $Stop, $Out)

    function Read-WithContract([string]$p) {
        for ($i = 0; $i -lt 3; $i++) {
            try { return [IO.File]::ReadAllText($p) }
            catch {
                $e = $_.Exception
                while ($e.InnerException) { $e = $e.InnerException }
                if ($e -is [System.IO.IOException] -or $e -is [System.UnauthorizedAccessException]) {
                    Start-Sleep -Milliseconds 20
                    continue
                }
                throw
            }
        }
        return $null
    }

    $reads = 0; $missing = 0; $locked = 0; $bad = 0
    while (-not (Test-Path -LiteralPath $Stop)) {
        $text = Read-WithContract $Path
        $reads++
        if ($null -eq $text) { $missing++ }
        else {
            try { $null = ConvertFrom-Json $text; Start-Sleep -Milliseconds 2 }
            catch { $bad++ }
        }
    }
    @{ reads = $reads; missing = $missing; locked = $locked; bad = $bad } |
        ConvertTo-Json -Compress | Set-Content -LiteralPath $Out
}).AddArgument($policyPath).AddArgument($stop).AddArgument($out)

$handle = $reader.BeginInvoke()

$modes = @('manual', 'trusted_lan', 'strict_paired')
$written = 0
for ($i = 0; $i -lt $Writes; $i++) {
    $null = Set-RemoteDeclaredFirewallPolicy -HashiRoot $root -Policy $modes[$i % 3]
    $written++
    if ($GapMs -gt 0) { Start-Sleep -Milliseconds $GapMs }
}

Set-Content -LiteralPath $stop -Value 'stop'
$null = $reader.EndInvoke($handle)
$reader.Dispose()

if (-not (Test-Path -LiteralPath $out)) { throw 'the reader produced no report' }
$report = Get-Content -LiteralPath $out -Raw | ConvertFrom-Json

Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue

"writes=$written missing=$($report.missing) locked=$($report.locked) reads=$($report.reads) bad=$($report.bad)"
if ($report.missing -ne 0 -or $report.bad -ne 0) { exit 3 }
exit 0
