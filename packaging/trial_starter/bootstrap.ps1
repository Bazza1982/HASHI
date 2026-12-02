#requires -Version 5.1
<#
HASHI trial starter (P3). Script-sized on purpose: download, isolate, start, report.
Rules kept on purpose:
  * writes only under %LOCALAPPDATA%\HashiTrial (no admin, no registry, no PATH edits)
  * no secret is hardcoded; the trial key comes from trial.env next to this script
  * every download is pinned by SHA-256; a mismatch aborts before anything runs
  * -DryRun validates config and prints the plan without network or writes
#>
[CmdletBinding()]
param([switch]$DryRun, [switch]$NoLaunch)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch { }

$Root      = Split-Path -Parent $PSCommandPath
$TrialHome = Join-Path $env:LOCALAPPDATA 'HashiTrial'
$CfgPath   = Join-Path $Root 'trial.env'

function Write-Step([string]$m) { Write-Host "[..] $m" -ForegroundColor Cyan }
function Write-Ok([string]$m)   { Write-Host "[ok] $m" -ForegroundColor Green }
function Write-Warn2([string]$m){ Write-Host "[!!] $m" -ForegroundColor Yellow }
function Fail([string]$m, [int]$code = 1) { Write-Host "[FAIL] $m" -ForegroundColor Red; exit $code }

function Read-EnvFile([string]$path) {
    $map = @{}
    foreach ($line in Get-Content -LiteralPath $path -Encoding UTF8) {
        if ($line -match '^\s*$' -or $line -match '^\s*#') { continue }
        $i = $line.IndexOf('='); if ($i -lt 1) { continue }
        $map[$line.Substring(0, $i).Trim()] = $line.Substring($i + 1).Trim()
    }
    return $map
}

function Get-Sha256([string]$path) { return (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant() }

function Save-Pinned([string]$name, [string]$url, [string]$sha, [string]$dest) {
    if (Test-Path -LiteralPath $dest) {
        if ((Get-Sha256 $dest) -eq $sha) { Write-Ok "$name already present and verified"; return }
        Write-Warn2 "$name present but hash differs; re-downloading"
    }
    if ([string]::IsNullOrWhiteSpace($url)) { Fail "$name has no URL in trial.env" }
    $tmp = "$dest.part"
    Write-Step "downloading $name"
    $headers = @{}
    if ($url -like 'https://github.com/*' -and $env:HASHI_TRIAL_GITHUB_TOKEN) {
        $headers['Authorization'] = "Bearer $env:HASHI_TRIAL_GITHUB_TOKEN"
    }
    Invoke-WebRequest -Uri $url -OutFile $tmp -Headers $headers -UseBasicParsing -TimeoutSec 600
    $got = Get-Sha256 $tmp
    if ($got -ne $sha) { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue; Fail "$name SHA-256 mismatch (expected $sha, got $got)" }
    Move-Item -LiteralPath $tmp -Destination $dest -Force
    Write-Ok "$name verified"
}

# Archives may ship a single top-level folder; move that folder into place.
function Expand-Single([string]$zip, [string]$target, [string]$mustContain) {
    if (Test-Path -LiteralPath $target) { return }
    $stage = "$target.extracting"
    if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Recurse -Force }
    Expand-Archive -LiteralPath $zip -DestinationPath $stage -Force
    $src = $stage
    $only = @(Get-ChildItem -LiteralPath $stage)
    if ($only.Count -eq 1 -and $only[0].PSIsContainer) { $src = $only[0].FullName }
    if (-not (Test-Path -LiteralPath (Join-Path $src $mustContain))) { Fail "archive layout unexpected: $mustContain missing in $zip" }
    Move-Item -LiteralPath $src -Destination $target
    Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
}

function Wait-Http([string]$url, [int]$timeoutSec, [string]$label) {
    $deadline = (Get-Date).AddSeconds($timeoutSec)
    while ((Get-Date) -lt $deadline) {
        try {
            $r = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 5
            if ($r.StatusCode -ge 200 -and $r.StatusCode -lt 500) { Write-Ok "$label responding ($($r.StatusCode))"; return $true }
        } catch { Start-Sleep -Milliseconds 750 }
    }
    return $false
}

# ---------------------------------------------------------------- config
if (-not (Test-Path -LiteralPath $CfgPath)) { Fail 'trial.env is missing next to this script' 2 }
$cfg = Read-EnvFile $CfgPath
$required = @('TRIAL_CUSTOMER','TRIAL_EXPIRES_AT','TRIAL_DEEPSEEK_KEY','UV_ZIP_URL','UV_ZIP_SHA256',
              'NODE_ZIP_URL','NODE_ZIP_SHA256','HASHI_SOURCE_URL','HASHI_SOURCE_SHA256',
              'WORKBENCH_BUNDLE_URL','WORKBENCH_BUNDLE_SHA256')
foreach ($k in $required) { if (-not $cfg.ContainsKey($k) -or [string]::IsNullOrWhiteSpace($cfg[$k])) { Fail "trial.env is missing $k" 3 } }
foreach ($k in $required | Where-Object { $_ -like '*_SHA256' }) {
    if ($cfg[$k] -notmatch '^[0-9a-fA-F]{64}$') { Fail "$k must be a 64-character hex SHA-256, got '$($cfg[$k])'" 3 }
}
if ($cfg['TRIAL_DEEPSEEK_KEY'] -match '^(REPLACE|YOUR|<)') { Fail 'TRIAL_DEEPSEEK_KEY still holds a placeholder; issue a scoped trial key first' 3 }
$expires = [datetime]::Parse($cfg['TRIAL_EXPIRES_AT'], [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::AdjustToUniversal)
if ((Get-Date).ToUniversalTime() -gt $expires) { Fail "trial expired on $($cfg['TRIAL_EXPIRES_AT'])" 4 }
$Port = if ($cfg.ContainsKey('HASHI_WORKBENCH_PORT') -and $cfg['HASHI_WORKBENCH_PORT']) { [int]$cfg['HASHI_WORKBENCH_PORT'] } else { 18800 }
Write-Ok "config valid for '$($cfg['TRIAL_CUSTOMER'])' (expires $($cfg['TRIAL_EXPIRES_AT']), UI port $Port)"

if ($DryRun) {
    Write-Host "`nPlan (no network, no writes):" -ForegroundColor Cyan
    foreach ($s in @('1 download uv (pinned) -> tools\uv','2 download portable Node (pinned) -> node\',
                     '3 download HASHI source (pinned) -> hashi\','4 download Workbench prebuilt bundle (pinned) -> workbench\',
                     '5 create isolated Python 3.12 venv and install HASHI requirements',
                     "6 write instance config under $TrialHome\instance",
                     '7 start HASHI core and wait for /api/health',
                     "8 start Workbench on 127.0.0.1:$Port and open the browser",
                     '9 write trial receipt (customer, expiry, pid, logs)')) { Write-Host "   $s" }
    Write-Ok 'dry run complete'
    exit 0
}

# ---------------------------------------------------------------- 0 workspace
New-Item -ItemType Directory -Force -Path $TrialHome, "$TrialHome\tools", "$TrialHome\logs", "$TrialHome\instance" | Out-Null

# ---------------------------------------------------------------- 1-4 payloads
Save-Pinned 'uv' "$($cfg['UV_ZIP_URL'])" "$($cfg['UV_ZIP_SHA256'])" "$TrialHome\tools\uv.zip"
Expand-Single "$TrialHome\tools\uv.zip" "$TrialHome\tools\uv" 'uv.exe'
$uv = Join-Path $TrialHome 'tools\uv\uv.exe'
Save-Pinned 'node' "$($cfg['NODE_ZIP_URL'])" "$($cfg['NODE_ZIP_SHA256'])" "$TrialHome\tools\node.zip"
Expand-Single "$TrialHome\tools\node.zip" "$TrialHome\node" 'node.exe'
$node = Join-Path $TrialHome 'node\node.exe'
Save-Pinned 'HASHI source' "$($cfg['HASHI_SOURCE_URL'])" "$($cfg['HASHI_SOURCE_SHA256'])" "$TrialHome\tools\hashi.zip"
Expand-Single "$TrialHome\tools\hashi.zip" "$TrialHome\hashi" 'main.py'
$hashiRoot = Join-Path $TrialHome 'hashi'
Save-Pinned 'Workbench bundle' "$($cfg['WORKBENCH_BUNDLE_URL'])" "$($cfg['WORKBENCH_BUNDLE_SHA256'])" "$TrialHome\tools\workbench.zip"
Expand-Single "$TrialHome\tools\workbench.zip" "$TrialHome\workbench" 'server'
$wbEntry = Join-Path $TrialHome 'workbench\server\index.js'
$wbUiDir = Join-Path $TrialHome 'workbench\dist'

# ---------------------------------------------------------------- 5 python
$venv = Join-Path $TrialHome 'py'
if (-not (Test-Path -LiteralPath (Join-Path $venv 'Scripts\python.exe'))) {
    Write-Step 'creating isolated Python 3.12 (uv; no system Python touched)'
    & $uv venv --python 3.12 $venv
    if ($LASTEXITCODE -ne 0) { Fail 'uv venv failed' 5 }
}
$py = Join-Path $venv 'Scripts\python.exe'
$marker = Join-Path $TrialHome 'tools\requirements.done'
if (-not (Test-Path -LiteralPath $marker)) {
    Write-Step 'installing HASHI requirements into the isolated venv'
    & $uv pip install --python $py -r (Join-Path $hashiRoot 'requirements.txt')
    if ($LASTEXITCODE -ne 0) { Fail 'uv pip install failed (network or pin problem)' 5 }
    Set-Content -LiteralPath $marker -Value (Get-Date).ToString('o') -Encoding ASCII
}

# ---------------------------------------------------------------- 6 config
$instanceHome = Join-Path $TrialHome 'instance'
@{ 'authorized_telegram_id' = 0; 'deepseek_api_key' = $cfg['TRIAL_DEEPSEEK_KEY'] } |
    ConvertTo-Json | Set-Content -LiteralPath (Join-Path $hashiRoot 'secrets.json') -Encoding UTF8
$agentsSrc = Join-Path $Root 'agents.trial.json'
$agentsDst = Join-Path $instanceHome 'agents.json'
if ((Test-Path -LiteralPath $agentsSrc) -and -not (Test-Path -LiteralPath $agentsDst)) {
    Copy-Item -LiteralPath $agentsSrc -Destination $agentsDst
}
Write-Ok 'instance config written (trial key only; main product keys never shipped)'

# ---------------------------------------------------------------- 7 core
Write-Step 'starting HASHI core'
$coreLog = Join-Path $TrialHome 'logs\core.log'
$core = Start-Process -FilePath $py -PassThru -WindowStyle Hidden -WorkingDirectory $hashiRoot `
    -ArgumentList @('-I','-B',(Join-Path $hashiRoot 'main.py'),'--bridge-home',$instanceHome) `
    -RedirectStandardOutput $coreLog -RedirectStandardError (Join-Path $TrialHome 'logs\core.err.log')
if (-not (Wait-Http "http://127.0.0.1:$Port/api/health" 180 'HASHI core')) {
    Fail "HASHI core did not answer /api/health on port $Port; see $coreLog" 7
}

# ---------------------------------------------------------------- 8 workbench
if (-not $NoLaunch) {
    if (-not (Test-Path -LiteralPath $wbEntry)) { Write-Warn2 'bundle has no server/index.js; skipping the UI' }
    else {
        Write-Step "starting Workbench on 127.0.0.1:$Port"
        $env:PORT = "$Port"
        $env:HASHI_WORKBENCH_HOST = '127.0.0.1'
        $env:HASHI_WORKBENCH_INSTANCE_ID = 'trial'
        $env:HASHI_WORKBENCH_AGENTS_JSON = $agentsDst
        $env:HASHI_WORKBENCH_STATE_DIR = (Join-Path $TrialHome 'workbench-state')
        if (Test-Path -LiteralPath $wbUiDir) { $env:HASHI_WORKBENCH_UI_DIR = $wbUiDir }
        New-Item -ItemType Directory -Force -Path $env:HASHI_WORKBENCH_STATE_DIR | Out-Null
        Start-Process -FilePath $node -PassThru -WindowStyle Hidden -WorkingDirectory (Join-Path $TrialHome 'workbench') `
            -ArgumentList @($wbEntry) -RedirectStandardOutput (Join-Path $TrialHome 'logs\workbench.log') `
            -RedirectStandardError (Join-Path $TrialHome 'logs\workbench.err.log') | Out-Null
        if (-not (Wait-Http "http://127.0.0.1:$Port/" 120 'Workbench')) {
            Fail "Workbench did not answer on port $Port; see $TrialHome\logs\workbench.log" 8
        }
        Start-Process "http://127.0.0.1:$Port/"
    }
}

# ---------------------------------------------------------------- 9 receipt
[ordered]@{
    customer   = $cfg['TRIAL_CUSTOMER']
    expires_at = $cfg['TRIAL_EXPIRES_AT']
    started_at = (Get-Date).ToUniversalTime().ToString('o')
    ui_url     = "http://127.0.0.1:$Port/"
    core_pid   = $core.Id
    home       = $TrialHome
    logs       = "$TrialHome\logs"
} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $TrialHome 'trial-state.json') -Encoding UTF8
Write-Ok "ready: http://127.0.0.1:$Port/  (logs: $TrialHome\logs)"
Write-Host 'Ask your agent one real question to confirm the trial key works.' -ForegroundColor Cyan
