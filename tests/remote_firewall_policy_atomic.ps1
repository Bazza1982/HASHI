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

    $State = [hashtable]::Synchronized(@{ stop = $false; missing = 0; locked = 0; reads = 0; bad = 0 })
    $Reader = [PowerShell]::Create()
    $null = $Reader.AddScript({
        param($Path, $State)
        while (-not $State.stop) {
            try {
                $Text = [IO.File]::ReadAllText($Path)
                $State.reads = $State.reads + 1
                if ($Text -notmatch '"policy"\s*:\s*"(manual|trusted_lan|strict_paired)"') { $State.bad = $State.bad + 1 }
            } catch [System.IO.FileNotFoundException] { $State.missing = $State.missing + 1 }
              catch [System.IO.DirectoryNotFoundException] { $State.missing = $State.missing + 1 }
              catch { $State.locked = $State.locked + 1 }
            Start-Sleep -Milliseconds 1
        }
    }).AddArgument($Path).AddArgument($State)
    $Handle = $Reader.BeginInvoke()

    $Policies = @('manual', 'trusted_lan', 'strict_paired')
    for ($i = 0; $i -lt 60; $i++) {
        Set-RemoteDeclaredFirewallPolicy -HashiRoot $Root -Policy $Policies[$i % 3] | Out-Null
    }

    $State.stop = $true
    $null = $Reader.EndInvoke($Handle)
    $Reader.Dispose()

    $Final = Get-Content -LiteralPath $Path -Raw
    if ($Final -notmatch '"policy"\s*:\s*"(manual|trusted_lan|strict_paired)"') { throw 'the final policy file is not a valid document' }
    "missing=$($State.missing) locked=$($State.locked) reads=$($State.reads) bad=$($State.bad)"
    if ($State.missing -ne 0) { exit 3 }
    if ($State.reads -eq 0) { exit 4 }
    if ($State.bad -ne 0) { exit 5 }
    exit 0
} finally {
    Remove-Item -LiteralPath $Root -Recurse -Force -ErrorAction SilentlyContinue
}
