$ErrorActionPreference = 'Stop'
$Script = Join-Path $PSScriptRoot '..\bin\hashi_remote_ctl.ps1' | Resolve-Path
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Script.Path, [ref]$tokens, [ref]$errors)
if ($errors -and $errors.Count) { throw "parse errors in the control script" }
$fn = $ast.Find({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Set-RemoteDeclaredFirewallPolicy' }, $true)
if (-not $fn) { throw 'Set-RemoteDeclaredFirewallPolicy is missing from the control script' }
Invoke-Expression $fn.Extent.Text

$Root = Join-Path ([IO.Path]::GetTempPath()) ('fwpol-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force -Path $Root | Out-Null
try {
    # The first write has no destination yet, so it must be a same-volume move.
    Set-RemoteDeclaredFirewallPolicy -HashiRoot $Root -Policy 'trusted_lan' | Out-Null
    $Path = Join-Path $Root 'remote\firewall_policy.json'
    if (-not (Test-Path -LiteralPath $Path)) { throw 'the first write left no policy file' }

    $State = [hashtable]::Synchronized(@{ stop = $false; missing = 0; locked = 0; reads = 0; bad = 0; transient = 0 })
    $Reader = [PowerShell]::Create()
    $null = $Reader.AddScript({
        param($Path, $State)
        # The reader obeys the product contract instead of a bare ReadAllText:
        # read_policy retries the swap window (~60 ms) before it fails closed,
        # so an unrecovered miss is the only failure this probe may report.
        while (-not $State.stop) {
            $Text = $null
            for ($Attempt = 0; $Attempt -lt 3; $Attempt++) {
                try {
                    $Text = [IO.File]::ReadAllText($Path)
                    $State.reads = $State.reads + 1
                    break
                } catch {
                    # PowerShell wraps a failing .NET call, so unwrap before
                    # classifying; otherwise every miss looks like "locked".
                    $Failure = $_.Exception
                    while ($Failure.InnerException -and ($Failure -is [System.Management.Automation.MethodInvocationException] -or $Failure -is [System.Management.Automation.RuntimeException])) {
                        $Failure = $Failure.InnerException
                    }
                    $Retryable = ($Failure -is [System.IO.IOException]) -or ($Failure -is [System.UnauthorizedAccessException])
                    if ((-not $Retryable) -or ($Attempt -eq 2)) {
                        if ($Failure -is [System.IO.FileNotFoundException] -or $Failure -is [System.IO.DirectoryNotFoundException]) { $State.missing = $State.missing + 1 }
                        else { $State.locked = $State.locked + 1 }
                        break
                    }
                    $State.transient = $State.transient + 1
                    Start-Sleep -Milliseconds 20
                }
            }
            if (($null -ne $Text) -and ($Text -notmatch '"policy"\s*:\s*"(manual|trusted_lan|strict_paired)"')) { $State.bad = $State.bad + 1 }
            Start-Sleep -Milliseconds 1
        }
    }).AddArgument($Path).AddArgument($State)
    $Handle = $Reader.BeginInvoke()

    $Policies = @('manual', 'trusted_lan', 'strict_paired')
    # 60 rewrites with a 10 ms gap: still four orders of magnitude faster than the
    # 120 s maintenance tick, but no longer a zero-gap storm that no real reader meets.
    for ($i = 0; $i -lt 60; $i++) {
        Set-RemoteDeclaredFirewallPolicy -HashiRoot $Root -Policy $Policies[$i % 3] | Out-Null
        Start-Sleep -Milliseconds 10
    }

    $State.stop = $true
    $null = $Reader.EndInvoke($Handle)
    $Reader.Dispose()

    $Final = Get-Content -LiteralPath $Path -Raw
    if ($Final -notmatch '"policy"\s*:\s*"(manual|trusted_lan|strict_paired)"') { throw 'the final policy file is not a valid document' }
    "missing=$($State.missing) locked=$($State.locked) reads=$($State.reads) bad=$($State.bad) transient=$($State.transient)"
    if ($State.missing -ne 0) { exit 3 }
    if ($State.reads -eq 0) { exit 4 }
    if ($State.bad -ne 0) { exit 5 }
    exit 0
} finally {
    Remove-Item -LiteralPath $Root -Recurse -Force -ErrorAction SilentlyContinue
}
