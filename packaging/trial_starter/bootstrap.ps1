#requires -Version 5.1
# HASHI trial starter (P3): official portable image -> qualified runtimes in place
# -> backend and web UI on separate ports. Writes only under %LOCALAPPDATA%\HashiTrial.
# Exit: 2 usage, 3 config, 4 provenance, 5 network, 6 runtime, 7 health.
[CmdletBinding()]
param([switch]$DryRun, [switch]$NoLaunch)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch { }
$Root = Split-Path -Parent $PSCommandPath
$TrialHome = Join-Path $env:LOCALAPPDATA 'HashiTrial'
$Image = Join-Path $TrialHome 'hashi'; $Data = Join-Path $TrialHome 'data'
$Logs = Join-Path $TrialHome 'logs'; $Tools = Join-Path $TrialHome 'tools'
$Hex64 = '^[0-9a-fA-F]{64}$'
function Say { param([string]$Text, [string]$Color = 'Gray') Write-Host $Text -ForegroundColor $Color }
function Fail { param([string]$Text, [int]$Code = 6) Say "FAIL: $Text" 'Red'; exit $Code }
function Step { param([int]$No, [string]$Text) Say "[$No/9] $Text" 'Cyan' }
function Read-EnvFile { param([string]$Path)
    $map = @{}
    foreach ($line in Get-Content -LiteralPath $Path -Encoding UTF8) {
        $t = $line.Trim(); $i = $t.IndexOf('='); if ($t -match '^#' -or $i -lt 1) { continue }
        $map[$t.Substring(0, $i).Trim()] = $t.Substring($i + 1).Trim().Trim('"')
    }
    $map
}
function Get-Sha256 { param([string]$Path) (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant() }
# Pinned download: GitHub release assets need the API endpoint with an
# octet-stream Accept header; a token is read from env, never written.
function Save-Pinned { param([string]$Name, [string]$Url, [string]$Sha, [string]$Dest)
    if (Test-Path -LiteralPath $Dest) {
        if ((Get-Sha256 $Dest) -eq $Sha) { Say "      $Name already downloaded (pin verified)" 'Green'; return }
        Remove-Item -LiteralPath $Dest -Force
    }
    $headers = @{}; $headers['Accept'] = if ($Url -like 'https://api.github.com/repos/*/releases/assets/*') { 'application/octet-stream' } else { '*/*' }
    if ($env:HASHI_TRIAL_GITHUB_TOKEN -and $Url -like 'https://*github*') { $headers['Authorization'] = "Bearer $($env:HASHI_TRIAL_GITHUB_TOKEN)" }
    $part = "$Dest.part"
    try {
        Invoke-WebRequest -Uri $Url -OutFile $part -Headers $headers -UseBasicParsing -TimeoutSec 1800
        if ((Get-Sha256 $part) -ne $Sha) { Remove-Item -LiteralPath $part -Force; Fail "sha256 mismatch: $Name" 4 }
        Move-Item -LiteralPath $part -Destination $Dest -Force
        Say "      $Name downloaded and pinned" 'Green'
    } catch [System.Net.WebException], [System.IO.IOException] { Fail "download failed: $Name ($($_.Exception.Message))" 5 }
}
function Expand-Single { param([string]$Zip, [string]$Target, [string]$MustContain)
    if (Test-Path -LiteralPath (Join-Path $Target $MustContain)) { Say "      $MustContain present" 'Green'; return }
    $tmp = Join-Path $TrialHome ('stage-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $tmp -Force | Out-Null
    try {
        Expand-Archive -LiteralPath $Zip -DestinationPath $tmp -Force
        $source = $tmp
        if (-not (Test-Path -LiteralPath (Join-Path $tmp $MustContain))) {
            $nested = Get-ChildItem -LiteralPath $tmp -Directory |
                Where-Object { Test-Path -LiteralPath (Join-Path $_.FullName $MustContain) } | Select-Object -First 1
            if (-not $nested) { Fail "payload lacks $MustContain" 4 }
            $source = $nested.FullName
        }
        New-Item -ItemType Directory -Path $Target -Force | Out-Null
        Copy-Item -Path (Join-Path $source '*') -Destination $Target -Recurse -Force
    } finally { Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue }
    if (-not (Test-Path -LiteralPath (Join-Path $Target $MustContain))) { Fail "payload lacks $MustContain after copy" 4 }
    Say "      $MustContain present" 'Green'
}
function Wait-Http { param([string]$Url, [int]$Seconds, [string]$Label)
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        try { $r = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 5
            if ($r.StatusCode -lt 500) { Say "      $Label answered on $Url" 'Green'; return $r } } catch { Start-Sleep -Milliseconds 500 }
    }
    Fail "$Label did not answer on $Url within ${Seconds}s (logs: $Logs)" 7
}
# Packed Core interpreter: expand against the capsule's own file table only.
function Expand-CorePayload { param([string]$ImageRoot)
    if (Test-Path -LiteralPath (Join-Path $ImageRoot 'runtime\core\python.exe')) { Say '      Core interpreter already expanded' 'Green'; return }
    $capsulePath = Join-Path $ImageRoot 'runtime\role-capsule.json'
    $capsule = if (Test-Path -LiteralPath $capsulePath) { Get-Content -LiteralPath $capsulePath -Raw -Encoding UTF8 | ConvertFrom-Json }
    if ($null -eq $capsule -or $capsule.schema_version -ne 2) { Fail 'role capsule is missing or not packed as expected' 6 }
    $record = $capsule.payloads.'runtime/core'
    if ($null -eq $record) { Fail 'role capsule has no runtime/core payload' 6 }
    $archive = Join-Path $ImageRoot $record.archive
    if ((Get-Sha256 $archive) -ne $record.sha256) { Fail 'core payload archive does not match its pin' 4 }
    $table = @{}
    foreach ($p in $capsule.roles.core.files.PSObject.Properties) { $table[$p.Name] = [string]$p.Value }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $tmp = Join-Path $ImageRoot ('runtime\.core-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $tmp -Force | Out-Null; $zip = [IO.Compression.ZipFile]::OpenRead($archive)
    try {
        foreach ($entry in $zip.Entries) {
            $name = $entry.FullName
            if (-not $table.ContainsKey($name)) { Fail "core payload member is not in the capsule: $name" 4 }
            if ($name.StartsWith('/') -or $name -match '(^|/)\.\.(/|$)') { Fail "unsafe core payload member: $name" 4 }
            $dest = Join-Path $tmp ($name -replace '/', '\')
            New-Item -ItemType Directory -Path (Split-Path -Parent $dest) -Force | Out-Null; $in = $entry.Open()
            try { $out = [IO.File]::Create($dest); try { $in.CopyTo($out) } finally { $out.Dispose() } } finally { $in.Dispose() }
            if ((Get-Sha256 $dest) -ne $table[$name]) { Fail "core payload member hash mismatch: $name" 4 }
        }
    } finally { $zip.Dispose() }
    Move-Item -LiteralPath $tmp -Destination (Join-Path $ImageRoot 'runtime\core')
    Say '      Core interpreter expanded and verified' 'Green'
}
# The same canonical operations the official portable installer runs.
function Invoke-Qualifier { param([string]$Operation)
    $python = Join-Path $Image 'runtime\core\python.exe'
    $qualifier = Join-Path $Image 'app\hashi\scripts\qualify_portable_runtime.py'
    if (-not (Test-Path -LiteralPath $qualifier)) { Fail "qualifier missing: $qualifier" 6 }
    & $python -I -B $qualifier $Operation --image-root $Image
    if ($LASTEXITCODE -ne 0) { Fail "runtime $Operation failed with exit code $LASTEXITCODE" 6 }
    Say "      runtime $Operation ok" 'Green'
}
if (-not (Test-Path -LiteralPath (Join-Path $Root 'trial.env'))) { Fail 'trial.env is missing next to bootstrap.ps1' 2 }
$cfg = Read-EnvFile (Join-Path $Root 'trial.env')
$required = @('TRIAL_CUSTOMER', 'TRIAL_EXPIRES_AT', 'TRIAL_DEEPSEEK_KEY', 'HASHI_IMAGE_URL',
    'HASHI_IMAGE_SHA256', 'NODE_ZIP_URL', 'NODE_ZIP_SHA256', 'WORKBENCH_BUNDLE_URL', 'WORKBENCH_BUNDLE_SHA256')
$pinned = @('HASHI_IMAGE_SHA256', 'NODE_ZIP_SHA256', 'WORKBENCH_BUNDLE_SHA256')
$urls = @('HASHI_IMAGE_URL', 'NODE_ZIP_URL', 'WORKBENCH_BUNDLE_URL')
foreach ($key in $required) { if (-not $cfg[$key]) { Fail "trial.env is missing $key" 3 } }
foreach ($key in @('TRIAL_CUSTOMER', 'TRIAL_DEEPSEEK_KEY') + $pinned) {
    if ($cfg[$key] -match 'REPLACE|PLACEHOLDER') { Fail "trial.env still has a placeholder in $key" 3 }
}
foreach ($key in $pinned) { if ($cfg[$key] -notmatch $Hex64) { Fail "$key must be 64 hex characters" 3 } }
# A SHA-256 pin means nothing if the bytes behind the URL can move.
foreach ($key in $urls) {
    if ($cfg[$key] -match 'refs/heads/|/archive/main|/zip/refs/|/latest/|DOWNLOAD_URL') {
        Fail "$key must pin an immutable versioned asset, not a moving branch ($($cfg[$key]))" 4
    }
}
$expires = [datetime]::MinValue
if (-not [datetime]::TryParse($cfg['TRIAL_EXPIRES_AT'], [ref]$expires)) { Fail 'TRIAL_EXPIRES_AT must be a date' 3 }
if ($expires -lt (Get-Date)) { Fail "trial already expired at $($cfg['TRIAL_EXPIRES_AT'])" 3 }
$BackendPort = if ($cfg['HASHI_BACKEND_PORT']) { [int]$cfg['HASHI_BACKEND_PORT'] } else { 18800 }
$WebPort = if ($cfg['HASHI_WEB_PORT']) { [int]$cfg['HASHI_WEB_PORT'] } else { 18802 }
if ($WebPort -eq $BackendPort) { Fail 'HASHI_WEB_PORT must differ from HASHI_BACKEND_PORT' 3 }
if ($DryRun) {
    Say "HASHI trial starter - dry run for $($cfg['TRIAL_CUSTOMER'])" 'Cyan'
    $plan = @('verify config, pins and immutability', 'download and verify the portable image', 'expand the qualified Core runtime',
        'qualify both shipped runtimes in place', 'download the Node runtime', 'download the prebuilt Workbench bundle',
        "write instance config (backend $BackendPort, web $WebPort)", 'start the backend and wait for health',
        'start the web UI, prove it drives this instance, open the browser')
    for ($i = 0; $i -lt $plan.Count; $i++) { Step ($i + 1) $plan[$i] }
    Say "Nothing was downloaded or written. Target: $TrialHome" 'Yellow'
    exit 0
}
New-Item -ItemType Directory -Path $TrialHome, $Data, $Logs, $Tools -Force | Out-Null
Step 1 'Verifying configuration, pins and immutability'
Say "      customer $($cfg['TRIAL_CUSTOMER']) valid until $($cfg['TRIAL_EXPIRES_AT'])" 'Green'
Step 2 'Downloading and verifying the portable image'; $imageZip = Join-Path $Tools 'hashi-image.zip'
Save-Pinned 'HASHI image' $cfg['HASHI_IMAGE_URL'] $cfg['HASHI_IMAGE_SHA256'] $imageZip
Expand-Single $imageZip $Image 'runtime\role-capsule.json'
if (-not (Test-Path -LiteralPath (Join-Path $Image 'app\hashi\main.py'))) { Fail 'image lacks app\hashi\main.py' 4 }
Step 3 'Expanding the qualified Core runtime'
Expand-CorePayload $Image
Step 4 'Qualifying both shipped runtimes in place'
if (Test-Path -LiteralPath (Join-Path $Image 'runtime\hashi-runtime-release.json')) { Invoke-Qualifier 'verify-installed' }
else { Invoke-Qualifier 'expand-bundle'; Invoke-Qualifier 'qualify-installed' }
Step 5 'Downloading the Node runtime'
$nodeZip = Join-Path $Tools 'node.zip'
Save-Pinned 'Node runtime' $cfg['NODE_ZIP_URL'] $cfg['NODE_ZIP_SHA256'] $nodeZip
Expand-Single $nodeZip (Join-Path $TrialHome 'node') 'node.exe'
Step 6 'Downloading the prebuilt Workbench bundle'
$wbZip = Join-Path $Tools 'workbench.zip'
Save-Pinned 'Workbench bundle' $cfg['WORKBENCH_BUNDLE_URL'] $cfg['WORKBENCH_BUNDLE_SHA256'] $wbZip
Expand-Single $wbZip (Join-Path $TrialHome 'workbench') 'server\index.js'
Step 7 "Writing instance configuration (backend $BackendPort, web $WebPort)"
$agents = Get-Content -LiteralPath (Join-Path $Root 'agents.trial.json') -Raw -Encoding UTF8 | ConvertFrom-Json
$agents.global.workbench_port = $BackendPort
$agents.global.api_gateway_port = $BackendPort + 1
$agents | ConvertTo-Json -Depth 20 | Set-Content -LiteralPath (Join-Path $Data 'agents.json') -Encoding UTF8
@{ authorized_telegram_id = 0; deepseek_api_key = $cfg['TRIAL_DEEPSEEK_KEY']; trial = 'trial' } |
    ConvertTo-Json | Set-Content -LiteralPath (Join-Path $Data 'secrets.json') -Encoding UTF8
Say '      instance config written under the trial folder' 'Green'
Step 8 'Starting the backend and waiting for health'
$env:BRIDGE_HOME = $Data; $env:HASHI_WORKBENCH_URL = "http://127.0.0.1:$WebPort"
$env:PYTHONUTF8 = '1'; $env:PYTHONIOENCODING = 'utf-8'; $env:HASHI_WINDOWS_NATIVE_ONLY = '1'
$backend = Start-Process -FilePath (Join-Path $Image 'runtime\core\python.exe') -PassThru -WindowStyle Hidden `
    -ArgumentList @('-I', '-B', (Join-Path $Image 'app\hashi\main.py'), '--bridge-home', $Data, '--agents', 'agent') `
    -RedirectStandardOutput (Join-Path $Logs 'backend.out.log') -RedirectStandardError (Join-Path $Logs 'backend.err.log')
Say "      backend pid $($backend.Id)" 'Green'
$null = Wait-Http "http://127.0.0.1:$BackendPort/api/health" 180 'backend health'
Step 9 'Starting the web UI and proving it drives this instance'
$workbench = Join-Path $TrialHome 'workbench'
$connections = @{ active_connection = 'trial'; connections = @(@{ id = 'trial'; name = 'HASHI Trial'
    remote_url = "http://127.0.0.1:$BackendPort"; instance_id = 'HASHI-TRIAL'; shared_token = '' }) } | ConvertTo-Json -Depth 6 -Compress
$env:PORT = "$WebPort"; $env:HOST = '127.0.0.1'
$env:HASHI_WORKBENCH_STATE_DIR = Join-Path $TrialHome 'state'; $env:HASHI_WORKBENCH_UI_DIR = Join-Path $workbench 'ui\dist'
$env:HASHI_WORKBENCH_CONNECTIONS_JSON = $connections
$web = Start-Process -FilePath (Join-Path $TrialHome 'node\node.exe') -PassThru -WindowStyle Hidden `
    -ArgumentList @((Join-Path $workbench 'server\index.js')) -WorkingDirectory $workbench `
    -RedirectStandardOutput (Join-Path $Logs 'web.out.log') -RedirectStandardError (Join-Path $Logs 'web.err.log')
Say "      web pid $($web.Id)" 'Green'
$null = Wait-Http "http://127.0.0.1:$WebPort/api/hashi/connections" 120 'web connections'
$listed = Invoke-RestMethod -Uri "http://127.0.0.1:$WebPort/api/hashi/connections" -UseBasicParsing -TimeoutSec 15
if ($listed.active_connection -ne 'trial') { Fail 'web UI is not driving the trial connection' 7 }
$probe = Wait-Http "http://127.0.0.1:$WebPort/api/agents" 60 'instance agents through the web UI'
if ($probe.Content -notmatch 'HASHI-TRIAL') { Fail 'web UI did not reach this trial instance' 7 }
if (-not $NoLaunch) { Start-Process "http://127.0.0.1:$WebPort/"; Say '      browser opened' 'Green' }
@{ schema_version = 1; customer = $cfg['TRIAL_CUSTOMER']; expires_at = $cfg['TRIAL_EXPIRES_AT']
    backend_port = $BackendPort; web_port = $WebPort; image = $Image; logs = $Logs
    backend_pid = $backend.Id; web_pid = $web.Id; started_at = (Get-Date).ToString('o')
} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $TrialHome 'trial-state.json') -Encoding UTF8
Say "      ready: http://127.0.0.1:$WebPort/  (logs: $Logs)" 'Green'
Say 'Ask your agent one real question to confirm the trial key works.' 'Cyan'
