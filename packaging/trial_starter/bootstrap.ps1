#requires -Version 5.1
# HASHI trial starter (P3): official portable image -> qualified runtimes ->
# Remote + backend + web UI, each on its own port, paired by one shared token.
# Writes only under %LOCALAPPDATA%\HashiTrial.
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
function Step { param([int]$No, [string]$Text) Say "[$No/10] $Text" 'Cyan' }
function Read-EnvFile { param([string]$Path)
    $map = @{}
    foreach ($line in Get-Content -LiteralPath $Path -Encoding UTF8) {
        $t = $line.Trim(); $i = $t.IndexOf('='); if ($t -match '^#' -or $i -lt 1) { continue }
        $map[$t.Substring(0, $i).Trim()] = $t.Substring($i + 1).Trim().Trim('"')
    }
    $map
}
function Get-Sha256 { param([string]$Path) (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant() }
# True only for the pinned release-asset endpoint of the two allowed repositories.
function Test-AssetHost { param([object]$Uri)
    if ($Uri.Scheme -ne 'https' -or $Uri.Host -ne 'api.github.com') { return $false }
    return [bool]($Uri.AbsolutePath -match '^/repos/bazza1982/(hashi|hashi-workbench-v2)/releases/assets/\d+$')
}
# Pinned download: GitHub release assets need the API endpoint with an
# octet-stream Accept header; a token is read from env, never written.
function Save-Pinned { param([string]$Name, [string]$Url, [string]$Sha, [string]$Dest)
    if (Test-Path -LiteralPath $Dest) {
        if ((Get-Sha256 $Dest) -eq $Sha) { Say "      $Name already downloaded (pin verified)" 'Green'; return }
        Remove-Item -LiteralPath $Dest -Force
    }
    $uri = [uri]$Url
    $headers = @{}; $headers['Accept'] = '*/*'
    # The credential only ever reaches that one host and path. Any other host,
    # or another repository on the same host, never sees it.
    if (Test-AssetHost $uri) {
        $headers['Accept'] = 'application/octet-stream'
        if ($env:HASHI_TRIAL_GITHUB_TOKEN) { $headers['Authorization'] = "Bearer $($env:HASHI_TRIAL_GITHUB_TOKEN)" }
    } elseif ($env:HASHI_TRIAL_GITHUB_TOKEN -and $uri.Host -eq 'api.github.com') {
        Fail "asset URL is outside the allowed repositories: $Url" 4
    }
    $part = "$Dest.part"
    try {
        Invoke-WebRequest -Uri $Url -OutFile $part -Headers $headers -UseBasicParsing -TimeoutSec 1800
        if ((Get-Sha256 $part) -ne $Sha) { Remove-Item -LiteralPath $part -Force; Fail "sha256 mismatch: $Name" 4 }
        Move-Item -LiteralPath $part -Destination $Dest -Force
        Say "      $Name downloaded and pinned" 'Green'
    } catch [System.Net.WebException], [System.IO.IOException] { Fail "download failed: $Name ($($_.Exception.Message))" 5 }
}
# The install folder is stamped with the pin it was built from. A new pin means
# new bytes, so the program folder is rebuilt instead of silently reused.
function Expand-Single { param([string]$Name, [string]$Zip, [string]$Target, [string]$MustContain, [string]$Pin)
    $stamp = Join-Path $Target '.pin'
    $ready = (Test-Path -LiteralPath (Join-Path $Target $MustContain)) -and (Test-Path -LiteralPath $stamp) -and
        ((Get-Content -LiteralPath $stamp -Raw).Trim() -eq $Pin)
    if ($ready) { Say "      $Name already installed for pin $($Pin.Substring(0, 12))" 'Green'; return }
    if (Test-Path -LiteralPath $Target) { Remove-Item -LiteralPath $Target -Recurse -Force }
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
    Set-Content -LiteralPath $stamp -Value $Pin -Encoding ASCII
    Say "      $Name installed for pin $($Pin.Substring(0, 12))" 'Green'
}
function Wait-Http { param([string]$Url, [int]$Seconds, [string]$Label)
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        try { $r = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 5
            if ($r.StatusCode -lt 500) { Say "      $Label answered on $Url" 'Green'; return $r } } catch { Start-Sleep -Milliseconds 500 }
    }
    Fail "$Label did not answer on $Url within ${Seconds}s (logs: $Logs)" 7
}
# Windows quotes nothing for us: Start-Process joins an array with spaces, so a
# user folder with a space arrives split in two. Quote each argument the way
# CommandLineToArgvW parses it, then hand the process one already-quoted line.
function ConvertTo-QuotedArgument { param([string]$Value)
    if ($Value -eq '') { return '""' }
    if ($Value -notmatch '[\s"]') { return $Value }
    $sb = New-Object System.Text.StringBuilder; [void]$sb.Append('"'); $slashes = 0
    foreach ($ch in $Value.ToCharArray()) {
        if ($ch -eq '\') { $slashes++; continue }
        if ($ch -eq '"') { [void]$sb.Append('\' * ($slashes * 2 + 1)); [void]$sb.Append('"'); $slashes = 0; continue }
        if ($slashes -gt 0) { [void]$sb.Append('\' * $slashes); $slashes = 0 }
        [void]$sb.Append($ch)
    }
    if ($slashes -gt 0) { [void]$sb.Append('\' * ($slashes * 2)) }
    [void]$sb.Append('"'); $sb.ToString()
}
function Start-Hidden { param([string]$File, [string[]]$Arguments, [string]$Tag, [string]$WorkDir = '')
    $line = ($Arguments | ForEach-Object { ConvertTo-QuotedArgument ([string]$_) }) -join ' '
    $splat = @{ FilePath = $File; PassThru = $true; WindowStyle = 'Hidden'; ArgumentList = $line
        RedirectStandardOutput = (Join-Path $Logs "$Tag.out.log"); RedirectStandardError = (Join-Path $Logs "$Tag.err.log") }
    if ($WorkDir) { $splat['WorkingDirectory'] = $WorkDir }
    $proc = Start-Process @splat
    Say "      $Tag pid $($proc.Id)" 'Green'
    $proc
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
$RemotePort = if ($cfg['HASHI_REMOTE_PORT']) { [int]$cfg['HASHI_REMOTE_PORT'] } else { 18767 }
if ($WebPort -eq $BackendPort -or $RemotePort -eq $BackendPort -or $RemotePort -eq $WebPort) {
    Fail 'HASHI_BACKEND_PORT, HASHI_REMOTE_PORT and HASHI_WEB_PORT must differ' 3
}
if ($DryRun) {
    Say "HASHI trial starter - dry run for $($cfg['TRIAL_CUSTOMER'])" 'Cyan'
    $plan = @('verify config, pins and immutability', 'download and verify the portable image', 'expand the qualified Core runtime',
        'qualify both shipped runtimes in place', 'download the Node runtime', 'download the prebuilt Workbench bundle',
        "write instance config (backend $BackendPort, remote $RemotePort, web $WebPort)",
        'start Remote and wait for health', 'start the backend and wait for health',
        'start the web UI over Remote, prove the agent and instance, open the browser')
    for ($i = 0; $i -lt $plan.Count; $i++) { Step ($i + 1) $plan[$i] }
    Say "Nothing was downloaded or written. Target: $TrialHome" 'Yellow'
    exit 0
}
New-Item -ItemType Directory -Path $TrialHome, $Data, $Logs, $Tools -Force | Out-Null
Step 1 'Verifying configuration, pins and immutability'
Say "      customer $($cfg['TRIAL_CUSTOMER']) valid until $($cfg['TRIAL_EXPIRES_AT'])" 'Green'
Step 2 'Downloading and verifying the portable image'; $imageZip = Join-Path $Tools 'hashi-image.zip'
Save-Pinned 'HASHI image' $cfg['HASHI_IMAGE_URL'] $cfg['HASHI_IMAGE_SHA256'] $imageZip
Expand-Single 'HASHI image' $imageZip $Image 'runtime\role-capsule.json' $cfg['HASHI_IMAGE_SHA256']
if (-not (Test-Path -LiteralPath (Join-Path $Image 'app\hashi\main.py'))) { Fail 'image lacks app\hashi\main.py' 4 }
Step 3 'Expanding the qualified Core runtime'
Expand-CorePayload $Image
Step 4 'Qualifying both shipped runtimes in place'
if (Test-Path -LiteralPath (Join-Path $Image 'runtime\hashi-runtime-release.json')) { Invoke-Qualifier 'verify-installed' }
else { Invoke-Qualifier 'expand-bundle'; Invoke-Qualifier 'qualify-installed' }
Step 5 'Downloading the Node runtime'
$nodeZip = Join-Path $Tools 'node.zip'
Save-Pinned 'Node runtime' $cfg['NODE_ZIP_URL'] $cfg['NODE_ZIP_SHA256'] $nodeZip
Expand-Single 'Node runtime' $nodeZip (Join-Path $TrialHome 'node') 'node.exe' $cfg['NODE_ZIP_SHA256']
Step 6 'Downloading the prebuilt Workbench bundle'
$wbZip = Join-Path $Tools 'workbench.zip'
Save-Pinned 'Workbench bundle' $cfg['WORKBENCH_BUNDLE_URL'] $cfg['WORKBENCH_BUNDLE_SHA256'] $wbZip
Expand-Single 'Workbench bundle' $wbZip (Join-Path $TrialHome 'workbench') 'server\index.js' $cfg['WORKBENCH_BUNDLE_SHA256']
Step 7 "Writing instance configuration (backend $BackendPort, remote $RemotePort, web $WebPort)"
$agentsPath = Join-Path $Data 'agents.json'
$agents = Get-Content -LiteralPath (Join-Path $Root 'agents.trial.json') -Raw -Encoding UTF8 | ConvertFrom-Json
$agents.global.workbench_port = $BackendPort
$agents.global.api_gateway_port = $BackendPort + 1
$agents.global.remote_port = $RemotePort
$agents | ConvertTo-Json -Depth 20 | Set-Content -LiteralPath $agentsPath -Encoding UTF8
# The agent filter must name the agents this template actually ships, or the
# core starts with nothing to talk to.
$names = @($agents.agents | ForEach-Object { [string]$_.name } | Where-Object { $_ })
if ($names.Count -lt 1) { Fail 'agents.trial.json ships no agent name' 3 }
# Remote and Workbench authenticate with one shared token read from the same
# instance secrets file, so the pair cannot drift apart.
$secretPath = Join-Path $Data 'secrets.json'
$previous = if (Test-Path -LiteralPath $secretPath) { Get-Content -LiteralPath $secretPath -Raw -Encoding UTF8 | ConvertFrom-Json } else { $null }
$sharedToken = [string]$previous.hashi_remote_shared_token
if (-not $sharedToken) { $sharedToken = ([guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N')) }
@{ authorized_telegram_id = 0; deepseek_api_key = $cfg['TRIAL_DEEPSEEK_KEY']; trial = 'trial'
    hashi_remote_shared_token = $sharedToken } | ConvertTo-Json | Set-Content -LiteralPath $secretPath -Encoding UTF8
Say "      agent(s): $($names -join ', '); shared token written for Remote and Workbench" 'Green'
Step 8 'Starting Remote and waiting for health'
Remove-Item Env:PYTHONHOME, Env:PYTHONPATH, Env:PYTHONSTARTUP -ErrorAction SilentlyContinue
$core = Join-Path $Image 'runtime\core\python.exe'; $appRoot = Join-Path $Image 'app\hashi'
# Remote imports uvicorn, which the stdlib-only Core interpreter does not carry.
# Launch it from the Functions runtime the way the product does: instance root as
# cwd, code root on PYTHONPATH, -B so the sealed runtime gains no bytecode.
$remotePython = Join-Path $Image 'runtime\functions\python.exe'
if (-not (Test-Path -LiteralPath $remotePython)) { Fail 'the shipped Functions runtime is missing; Remote cannot start' 6 }
$env:PYTHONPATH = $appRoot
try {
    $remote = Start-Hidden $remotePython @('-B', '-m', 'remote', '--host', '127.0.0.1', '--port', "$RemotePort",
        '--workbench-port', "$BackendPort", '--hashi-root', $Data, '--instance-id', 'HASHI-TRIAL',
        '--no-tls', '--no-lan-mode') 'remote' $Data
} finally { Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue }
$null = Wait-Http "http://127.0.0.1:$RemotePort/health" 180 'remote health'
Step 9 'Starting the backend and waiting for health'
$env:BRIDGE_HOME = $Data; $env:PYTHONUTF8 = '1'; $env:PYTHONIOENCODING = 'utf-8'; $env:HASHI_WINDOWS_NATIVE_ONLY = '1'
$backend = Start-Hidden $core @('-I', '-B', (Join-Path $appRoot 'main.py'), '--bridge-home', $Data,
    '--agents', ($names -join ',')) 'backend'
$null = Wait-Http "http://127.0.0.1:$BackendPort/api/health" 180 'backend health'
Step 10 'Starting the web UI over Remote and proving the chain'
$workbench = Join-Path $TrialHome 'workbench'
# Workbench only speaks to an instance through Remote's authenticated proxy, so
# the connection points at the Remote port and carries the same token.
$connections = @{ active_connection = 'trial'; connections = @(@{ id = 'trial'; display_name = 'HASHI Trial'
    remote_url = "http://127.0.0.1:$RemotePort"; enabled = $true }) } | ConvertTo-Json -Depth 6 -Compress
$env:PORT = "$WebPort"; $env:HOST = '127.0.0.1'; $env:HASHI_REMOTE_SHARED_TOKEN = $sharedToken
$env:HASHI_WORKBENCH_STATE_DIR = Join-Path $TrialHome 'state'; $env:HASHI_WORKBENCH_UI_DIR = Join-Path $workbench 'ui\dist'
$env:HASHI_WORKBENCH_CONNECTIONS_JSON = $connections
$web = Start-Hidden (Join-Path $TrialHome 'node\node.exe') @((Join-Path $workbench 'server\index.js')) 'web' $workbench
$null = Wait-Http "http://127.0.0.1:$WebPort/api/hashi/connections" 120 'web connections'
$null = Wait-Http "http://127.0.0.1:$WebPort/api/agents/$($names[0])/overview" 90 'trial agent through the web UI'
$state = Invoke-RestMethod -Uri "http://127.0.0.1:$WebPort/api/config" -UseBasicParsing -TimeoutSec 30
if ($state.hashi.active_connection -ne 'trial') { Fail 'web UI is not driving the trial connection' 7 }
if ($state.hashi.authenticated_instance_id -ne 'HASHI-TRIAL') {
    Fail "web UI did not authenticate against this instance (got '$($state.hashi.authenticated_instance_id)')" 7
}
if (-not $NoLaunch) { Start-Process "http://127.0.0.1:$WebPort/"; Say '      browser opened' 'Green' }
@{ schema_version = 1; customer = $cfg['TRIAL_CUSTOMER']; expires_at = $cfg['TRIAL_EXPIRES_AT']
    backend_port = $BackendPort; remote_port = $RemotePort; web_port = $WebPort; agent = $names[0]
    image = $Image; logs = $Logs; backend_pid = $backend.Id; remote_pid = $remote.Id; web_pid = $web.Id
    started_at = (Get-Date).ToString('o')
} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $TrialHome 'trial-state.json') -Encoding UTF8
Say "      ready: http://127.0.0.1:$WebPort/  (logs: $Logs)" 'Green'
Say 'Ask your agent one real question to confirm the trial key works.' 'Cyan'
