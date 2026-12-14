param(
    [Parameter(Position = 0)]
    [ValidateSet("register", "enable", "disable", "unregister", "install", "uninstall", "start", "stop", "restart", "status", "logs", "command", "doctor", "firewall-policy")]
    [string]$Action = "status",

    [string]$HashiRoot,
    [string]$CodeRoot,
    [string]$Python,
    [string]$TaskName,
    [string]$TaskUserId = $env:HASHI_REMOTE_TASK_USER,
    [string]$InstanceId = $env:HASHI_INSTANCE_ID,
    [string]$MaxTerminalLevel = $env:HASHI_REMOTE_MAX_TERMINAL_LEVEL,
    [string]$Discovery = $env:HASHI_REMOTE_DISCOVERY,
    [string]$Port = $env:HASHI_REMOTE_PORT,
    [switch]$NoTls,
    [switch]$Json,
    [ValidateSet("Text", "Json")] [string]$OutputFormat = "Text",
    [switch]$Repair,
    [ValidateSet("manual", "trusted_lan", "strict_paired")] [string]$Policy = "",
    [string[]]$PairedAddress = @(),
    # Test seam only: dot-source a stub file that shadows platform cmdlets so
    # deterministic doctor/repair contracts can be exercised without touching
    # the real firewall or triggering UAC. Empty in production.
    [string]$DiagnosticsStubFile = ""
)

$ErrorActionPreference = "Stop"

if ($Json) {
    $OutputFormat = "Json"
}

if ($DiagnosticsStubFile) {
    $StubPath = [System.IO.Path]::GetFullPath($DiagnosticsStubFile)
    if (-not (Test-Path -LiteralPath $StubPath -PathType Leaf)) {
        throw "Diagnostics stub file not found: $StubPath"
    }
    . $StubPath
}

if (-not $HashiRoot) {
    $HashiRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
}

# The instance home owns identity, configuration and state. Program assets
# may live in a separate checkout or installed distribution.
if (-not $CodeRoot) {
    $CodeRoot = $HashiRoot
}
$CodeRoot = [System.IO.Path]::GetFullPath($CodeRoot)
$HashiRoot = [System.IO.Path]::GetFullPath($HashiRoot)

if (-not $Python) {
    $VenvPython = Join-Path $HashiRoot ".venv\Scripts\python.exe"
    if (Test-Path $VenvPython) {
        $Python = $VenvPython
    } else {
        $Python = "python"
    }
}

$IdentityScript = Join-Path $CodeRoot "remote\supervisor_identity.py"
if (-not (Test-Path $IdentityScript)) {
    throw "Missing supervisor identity helper: $IdentityScript"
}
$IdentityArgs = @("-B", $IdentityScript, "--hashi-root", $HashiRoot, "--format", "json")
if ($InstanceId) {
    $IdentityArgs += @("--instance-id", $InstanceId)
}
$IdentityJson = & $Python @IdentityArgs
if ($LASTEXITCODE -ne 0) {
    throw "Could not resolve the Hashi Remote supervisor identity."
}
$SupervisorIdentity = $IdentityJson | ConvertFrom-Json
if (-not $TaskName) {
    $TaskName = $SupervisorIdentity.windows_task_name
}
if ($TaskName -match '[\\/]') {
    throw "Invalid Remote supervisor name: $TaskName"
}
# One name identifies this instance's Remote supervisor both as the installed
# Windows service and as the legacy scheduled task it replaces.
$ServiceName = $TaskName
$ServiceEntry = Join-Path $CodeRoot "remote\service.py"
if (-not [System.IO.Path]::IsPathRooted($Python)) {
    # A Windows service starts with %SystemRoot%\System32 as its working
    # directory, where a bare "python" would not resolve at boot.
    $Python = (Get-Command $Python -ErrorAction Stop).Source
}

$LogDir = Join-Path $HashiRoot "logs"
$LogPath = Join-Path $LogDir "hashi-remote-supervisor.log"
$ArgsList = @(
    "-B", "-m", "remote",
    "--hashi-root", [string]$HashiRoot,
    "--supervised",
    "--log-file", [string]$LogPath,
    "--instance-id", [string]$SupervisorIdentity.instance_id
)
if ($SupervisorIdentity.display_name) {
    $ArgsList += @("--display-name", [string]$SupervisorIdentity.display_name)
}
if ($SupervisorIdentity.workbench_port) {
    $ArgsList += @("--workbench-port", [string]$SupervisorIdentity.workbench_port)
}
$TaskRunner = Join-Path $PSScriptRoot "hashi_remote_task_runner.ps1"
$RestartController = Join-Path $CodeRoot "bin\hashi_restart_ctl.ps1"

if ($NoTls -or $env:HASHI_REMOTE_NO_TLS -eq "1") {
    $ArgsList += "--no-tls"
}
if ($MaxTerminalLevel) {
    $ArgsList += @("--max-terminal-level", $MaxTerminalLevel)
}
if ($Discovery) {
    $ArgsList += @("--discovery", $Discovery)
}
if ($Port) {
    $ArgsList += @("--port", $Port)
}

$ArgumentString = ($ArgsList -join " ")
$CommandPreview = "$Python $ArgumentString"

function Ensure-LogDir {
    New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
}

function Resolve-RemoteTaskPrincipal {
    $Candidate = $TaskUserId
    $Current = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    if (-not $Candidate) {
        $ExistingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($ExistingTask -and $ExistingTask.Principal -and $ExistingTask.Principal.UserId) {
            $Candidate = [string]$ExistingTask.Principal.UserId
        }
    }
    if (-not $Candidate) {
        $CurrentSid = [string]$Current.User.Value
        if ($CurrentSid -in @("S-1-5-18", "S-1-5-19", "S-1-5-20")) {
            throw "Remote setup is running as a Windows service account. Pass -TaskUserId for the intended Limited user."
        }
        $Candidate = [string]$Current.Name
    }
    try {
        if ($Candidate -match '^S-1-') {
            $SidObj = New-Object System.Security.Principal.SecurityIdentifier($Candidate)
            $Sid = [string]$SidObj.Value
            $Candidate = [string]$SidObj.Translate(
                [System.Security.Principal.NTAccount]
            ).Value
        } else {
            $Account = New-Object System.Security.Principal.NTAccount($Candidate)
            $Sid = [string]$Account.Translate(
                [System.Security.Principal.SecurityIdentifier]
            ).Value
        }
    } catch {
        throw "Could not resolve Remote task principal '$Candidate' to a Windows SID: $($_.Exception.Message)"
    }
    [PSCustomObject]@{
        UserId = $Candidate
        Sid = $Sid
    }
}

function Test-RemoteCredentialGrant {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Sid,
        # Withdrawal may only act on a grant this helper wrote itself; an
        # inherited ACE belongs to the parent and is not ours to remove.
        [switch]$ExplicitOnly
    )

    try {
        $Rules = (Get-Acl -LiteralPath $Path).GetAccessRules(
            $true, (-not $ExplicitOnly), [System.Security.Principal.SecurityIdentifier]
        )
    } catch {
        return $false
    }
    foreach ($Rule in $Rules) {
        if ([string]$Rule.IdentityReference.Value -ne $Sid) { continue }
        if ($Rule.AccessControlType -ne [System.Security.AccessControl.AccessControlType]::Allow) { continue }
        if (($Rule.FileSystemRights -band [System.Security.AccessControl.FileSystemRights]::FullControl) -eq
            [System.Security.AccessControl.FileSystemRights]::FullControl) {
            return $true
        }
    }
    return $false
}

function Protect-RemoteCredentialAccess {
    param(
        [Parameter(Mandatory = $true)]$Principal,
        # A switch that keeps the previous supervisor has to leave that
        # supervisor able to read the credential it is still running on: the
        # rewrite below replaces the DACL, so its principal must be named here.
        [string[]]$PreserveSid = @(),
        # Once the previous supervisor is retired its grant is no longer needed.
        [string[]]$WithdrawSid = @()
    )

    $SecretsPath = Join-Path $HashiRoot "secrets.json"
    if (-not (Test-Path -LiteralPath $SecretsPath -PathType Leaf)) {
        return
    }
    $Granted = @(@([string]$Principal.Sid) + @($PreserveSid | Where-Object { $_ }))
    # An elevated process can read through Administrators even when its Limited
    # task, with the same user SID, cannot, so only the ACL is evidence here.
    $Rewrite = $false
    foreach ($Sid in $Granted) {
        if (-not (Test-RemoteCredentialGrant -Path $SecretsPath -Sid $Sid)) { $Rewrite = $true }
    }
    foreach ($Sid in @($WithdrawSid | Where-Object { $_ })) {
        if (Test-RemoteCredentialGrant -Path $SecretsPath -Sid $Sid -ExplicitOnly) { $Rewrite = $true }
    }
    if (-not $Rewrite) {
        return
    }
    $PrivateFileTool = Join-Path (Split-Path -Parent $PSScriptRoot) "tools\private_files.py"
    if (-not (Test-Path -LiteralPath $PrivateFileTool -PathType Leaf)) {
        throw "Missing private-file ACL helper: $PrivateFileTool"
    }
    $ToolArguments = @()
    foreach ($Sid in $Granted) {
        $ToolArguments += @('--allow-full-control-sid', $Sid)
    }
    $ToolOutput = & $Python -B $PrivateFileTool @ToolArguments $SecretsPath 2>&1
    if ($LASTEXITCODE -ne 0) {
        $Details = ($ToolOutput | Out-String).Trim()
        throw "Could not grant Remote task principal '$($Principal.UserId)' access to secrets.json. $Details"
    }
}

function Get-RemoteTaskPrincipalSid {
    param($Task)

    if ($null -eq $Task -or $null -eq $Task.Principal) { return $null }
    $Candidate = [string]$Task.Principal.UserId
    if ([string]::IsNullOrWhiteSpace($Candidate)) { return $null }
    if ($Candidate -match '^S-1-') { return $Candidate }
    try {
        return [string](New-Object System.Security.Principal.NTAccount($Candidate)).Translate(
            [System.Security.Principal.SecurityIdentifier]
        ).Value
    } catch {
        # An unresolvable principal cannot be preserved, and guessing one would
        # grant access to the wrong account.
        return $null
    }
}

function Get-RemoteService {
    return Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
}

function Get-RemoteServicePrincipal {
    # Only a Windows service can start before somebody logs on. Its account must
    # still stay below the operator's credentials: peer terminal commands and
    # the LAN control API run as this account, so LocalSystem would hand them
    # full machine authority. A built-in service account needs no stored
    # password and is not a member of Administrators; the instance-bound fixed
    # tasks keep RunLevel Highest as the only elevated path.
    return [PSCustomObject]@{
        UserId = "NT AUTHORITY\LocalService"
        Sid = "S-1-5-19"
    }
}

$ServicePrincipal = Get-RemoteServicePrincipal

function New-RemoteServiceCommandLine {
    if ((@($ArgsList | Select-Object -First 3) -join ' ') -ne '-B -m remote') {
        throw "Unexpected Remote launch prefix in the supervisor argument list"
    }
    # $ArgsList begins with interpreter flags the legacy task runner needed; the
    # SCM entrypoint selects the module itself, so only Remote's own argv is
    # forwarded. Passing it as base64 JSON keeps nested paths and flags intact.
    $RemoteArgs = @($ArgsList | Select-Object -Skip 3)
    $Arguments = @(
        "-B", $ServiceEntry,
        "--service-name", $ServiceName,
        "--hashi-root", $HashiRoot
    )
    if ($RemoteArgs.Count -gt 0) {
        $ArgsJson = ConvertTo-Json -InputObject @($RemoteArgs) -Compress
        $Arguments += @(
            "--remote-args-base64",
            [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($ArgsJson))
        )
    }
    $Quoted = @(foreach ($Argument in $Arguments) {
        if ($Argument -match '[\s"]') {
            '"' + ($Argument -replace '"', '\"') + '"'
        } else {
            $Argument
        }
    })
    return ('"' + $Python + '" ' + ($Quoted -join ' '))
}

function Get-RemoteServiceDefinition {
    # Preserve the installed definition and running state before replacement.
    $Instance = Get-CimInstance -ClassName Win32_Service -Filter "Name='$ServiceName'" -ErrorAction Stop
    if ($null -eq $Instance) {
        return $null
    }
    $StartupType = switch ([string]$Instance.StartMode) {
        "Auto" { "Automatic" }
        "Manual" { "Manual" }
        default { "Disabled" }
    }
    return [PSCustomObject]@{
        PathName = [string]$Instance.PathName
        StartName = [string]$Instance.StartName
        StartupType = $StartupType
        WasRunning = [string]$Instance.State -eq "Running"
    }
}

function Remove-RemoteServiceDefinition {
    if ($null -eq (Get-RemoteService)) { return }
    Stop-Service -Name $ServiceName -Force -ErrorAction SilentlyContinue
    & sc.exe delete $ServiceName | Out-Null
    for ($Attempt = 0; $Attempt -lt 40; $Attempt++) {
        if ($null -eq (Get-RemoteService)) { return }
        Start-Sleep -Milliseconds 250
    }
    throw "Could not replace Remote service '$ServiceName': the previous registration is still marked for deletion"
}

function Set-RemoteServiceAccount {
    param([string]$UserId)
    # New-Service only expresses LocalSystem, so the account is applied to the
    # fresh registration and then read back: the identity peer terminal
    # commands actually inherit must be the intended one.
    & sc.exe config $ServiceName 'obj=' ('"' + $UserId + '"') 'password=' '""' | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Remote service '$ServiceName' rejected the account '$UserId'"
    }
    Assert-RemoteServiceAccount -UserId $UserId
}

function Assert-RemoteServiceAccount {
    param([string]$UserId)
    # The SCM record is the authority, not the request that produced it.
    $Installed = Get-CimInstance -ClassName Win32_Service -Filter "Name='$ServiceName'" -ErrorAction SilentlyContinue
    $InstalledAccount = if ($null -ne $Installed) { [string]$Installed.StartName } else { "" }
    if (-not $InstalledAccount.Equals($UserId, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Remote service '$ServiceName' runs as '$InstalledAccount' instead of '$UserId'"
    }
}

function Set-RemoteServiceRecovery {
    # Restart-on-failure parity with the retired task (one minute apart); SCM
    # accepts at most three actions per service.
    & sc.exe failure $ServiceName reset= 86400 actions= restart/60000/restart/60000/restart/60000 | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Remote service '$ServiceName' rejected its restart policy"
    }
    # The SCM host reports a failed start as SERVICE_STOPPED with a nonzero
    # exit status. SCM only runs the actions above for that kind of exit when
    # non-crash failures are enabled for the service.
    & sc.exe failureflag $ServiceName 1 | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Remote service '$ServiceName' rejected its non-crash failure policy"
    }
    $FailureFlag = Get-ItemProperty `
        -Path "HKLM:\SYSTEM\CurrentControlSet\Services\$ServiceName" `
        -Name FailureActionsOnNonCrashFailures -ErrorAction SilentlyContinue
    if ($null -eq $FailureFlag -or [int]$FailureFlag.FailureActionsOnNonCrashFailures -ne 1) {
        throw "Remote service '$ServiceName' would not restart after a reported start failure"
    }
}

function Set-RemoteServiceSidType {
    # Every service carries its own SID (NT SERVICE\<name>), while all
    # instances share the NT AUTHORITY\LocalService account. Delegating the
    # fixed tasks to the service SID is what keeps two instances on one host
    # unable to trigger each other's restart.
    & sc.exe sidtype $ServiceName unrestricted | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Remote service '$ServiceName' rejected its per-service SID"
    }
    $SidType = Get-ItemProperty `
        -Path "HKLM:\SYSTEM\CurrentControlSet\Services\$ServiceName" `
        -Name ServiceSidType -ErrorAction SilentlyContinue
    if ($null -eq $SidType -or [int]$SidType.ServiceSidType -ne 1) {
        throw "Remote service '$ServiceName' has no per-service SID, so its fixed tasks cannot be delegated per instance"
    }
}

function Get-RemoteServiceSid {
    # The per-service SID (NT SERVICE\<name>) is the identity that actually runs
    # the supervisor: credentials and runtime directories are granted to it, so
    # two instances on one host never share a grant.
    param([switch]$AllowMissing)

    if ($null -eq (Get-RemoteService)) {
        if ($AllowMissing) { return $null }
        throw "Remote service '$ServiceName' is not registered"
    }
    $Output = (& sc.exe showsid $ServiceName 2>&1 | Out-String)
    if ($Output -match '(S-1-5-80(?:-\d+){5})') {
        return $Matches[1]
    }
    throw "Could not read the service SID of '$ServiceName': $($Output.Trim())"
}

function Get-RemoteTriggerSid {
    # Only this instance's own service SID may start its fixed tasks: the
    # shared account SID would also match a second instance on the same host.
    # A host that still runs only the retired logon task has no instance SID to
    # delegate to; handing out the shared account SID there would re-create the
    # very widening this migration removes, so it delegates nothing and the
    # existing task ACL is left exactly as it is.
    return (Get-RemoteServiceSid -AllowMissing)
}

function Get-RemoteRuntimePrincipal {
    # Whatever identity starts the supervisor owns its credential access: the
    # per-instance service SID once the service exists, the operator while only
    # the retired logon task does.
    param($ResolvedPrincipal)

    $Sid = Get-RemoteServiceSid -AllowMissing
    if ($Sid) {
        return [PSCustomObject]@{
            UserId = "NT SERVICE\$ServiceName"
            Sid = $Sid
        }
    }
    return $ResolvedPrincipal
}

function Initialize-RemoteInterpreterAccessCheck {
    if ("HashiRemoteInterpreterAccess" -as [type]) { return }
    Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Security.Principal;

public static class HashiRemoteInterpreterAccess {
    [StructLayout(LayoutKind.Sequential)]
    struct SidAndAttributes {
        public IntPtr Sid;
        public uint Attributes;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct AccessRequest {
        public uint DesiredAccess;
        public IntPtr PrincipalSelfSid;
        public IntPtr ObjectTypeList;
        public uint ObjectTypeListLength;
        public IntPtr OptionalArguments;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct AccessReply {
        public uint ResultListLength;
        public IntPtr GrantedAccessMask;
        public IntPtr SaclEvaluationResults;
        public IntPtr Error;
    }

    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool LogonUser(string user, string domain, string password,
        int logonType, int provider, out IntPtr token);
    [DllImport("kernel32.dll")]
    static extern bool CloseHandle(IntPtr handle);
    [DllImport("authz.dll", SetLastError = true)]
    static extern bool AuthzInitializeResourceManager(uint flags, IntPtr accessCheck, IntPtr computeGroups,
        IntPtr freeGroups, IntPtr name, out IntPtr manager);
    [DllImport("authz.dll", SetLastError = true)]
    static extern bool AuthzInitializeContextFromToken(uint flags, IntPtr token, IntPtr manager,
        IntPtr expiration, long identifier, IntPtr arguments, out IntPtr context);
    [DllImport("authz.dll", SetLastError = true)]
    static extern bool AuthzAddSidsToContext(IntPtr context, ref SidAndAttributes sid, uint sidCount,
        IntPtr restrictedSids, uint restrictedSidCount, out IntPtr serviceContext);
    [DllImport("authz.dll", SetLastError = true)]
    static extern bool AuthzAccessCheck(uint flags, IntPtr context, ref AccessRequest request,
        IntPtr audit, byte[] descriptor, IntPtr optionalDescriptors, uint optionalCount,
        ref AccessReply reply, IntPtr cachedResults);
    [DllImport("authz.dll")]
    static extern bool AuthzFreeContext(IntPtr context);
    [DllImport("authz.dll")]
    static extern bool AuthzFreeResourceManager(IntPtr manager);

    public static bool[] Check(string serviceSid, byte[][] descriptors, bool[] readOnly) {
        const uint NoAudit = 1;
        const int ServiceLogon = 5;
        const uint EnabledGroup = 4;
        const int Read = 0x120089; // FILE_GENERIC_READ
        const int ReadAndExecute = 0x1200A9; // FILE_GENERIC_READ | FILE_GENERIC_EXECUTE

        IntPtr token = IntPtr.Zero, manager = IntPtr.Zero, context = IntPtr.Zero;
        IntPtr serviceContext = IntPtr.Zero, result = IntPtr.Zero;
        GCHandle sidBuffer = default(GCHandle);
        try {
            // Use the actual service logon groups and add the instance SID the SCM enables.
            if (!LogonUser("LOCAL SERVICE", "NT AUTHORITY", null, ServiceLogon, 0, out token) ||
                !AuthzInitializeResourceManager(NoAudit, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero, out manager) ||
                !AuthzInitializeContextFromToken(0, token, manager, IntPtr.Zero, 0, IntPtr.Zero, out context))
                throw new Win32Exception();

            var sid = new SecurityIdentifier(serviceSid);
            var bytes = new byte[sid.BinaryLength];
            sid.GetBinaryForm(bytes, 0);
            sidBuffer = GCHandle.Alloc(bytes, GCHandleType.Pinned);
            var group = new SidAndAttributes { Sid = sidBuffer.AddrOfPinnedObject(), Attributes = EnabledGroup };
            if (!AuthzAddSidsToContext(context, ref group, 1, IntPtr.Zero, 0, out serviceContext))
                throw new Win32Exception();

            result = Marshal.AllocHGlobal(2 * sizeof(int));
            var request = new AccessRequest();
            var reply = new AccessReply {
                ResultListLength = 1, GrantedAccessMask = result, Error = IntPtr.Add(result, sizeof(int))
            };
            var allowed = new bool[descriptors.Length];
            for (int i = 0; i < descriptors.Length; i++) {
                request.DesiredAccess = (uint)(readOnly[i] ? Read : ReadAndExecute);
                if (!AuthzAccessCheck(0, serviceContext, ref request, IntPtr.Zero, descriptors[i],
                    IntPtr.Zero, 0, ref reply, IntPtr.Zero))
                    throw new Win32Exception();
                allowed[i] = Marshal.ReadInt32(reply.Error) == 0 &&
                    (Marshal.ReadInt32(reply.GrantedAccessMask) & request.DesiredAccess) == request.DesiredAccess;
            }
            return allowed;
        } finally {
            if (result != IntPtr.Zero) Marshal.FreeHGlobal(result);
            if (serviceContext != IntPtr.Zero) AuthzFreeContext(serviceContext);
            if (sidBuffer.IsAllocated) sidBuffer.Free();
            if (context != IntPtr.Zero) AuthzFreeContext(context);
            if (manager != IntPtr.Zero) AuthzFreeResourceManager(manager);
            if (token != IntPtr.Zero) CloseHandle(token);
        }
    }
}
'@
}

function Get-RemoteReadExecutePaths {
    param([Parameter(Mandatory = $true)][string]$Interpreter)

    # Everything the service opens before it can import a single module: the
    # launcher, the virtual environment around it, and the runtime that
    # environment was built on. A user-private base runtime is exactly what
    # makes an otherwise healthy install unable to start at boot.
    $Paths = New-Object System.Collections.Generic.List[string]
    $Paths.Add($Interpreter)
    $RuntimeDirectory = Split-Path -Parent $Interpreter
    $VenvRoot = Split-Path -Parent $RuntimeDirectory
    $Config = if ($VenvRoot) { Join-Path $VenvRoot "pyvenv.cfg" } else { $null }
    if ($Config -and (Test-Path -LiteralPath $Config -PathType Leaf)) {
        $Paths.Add($VenvRoot)
        $Paths.Add($Config)
        $BaseHome = $null
        foreach ($Line in Get-Content -LiteralPath $Config) {
            if ($Line -match '^\s*home\s*=\s*(.+?)\s*$') {
                $BaseHome = $Matches[1]
                break
            }
        }
        if (-not $BaseHome) {
            throw "Could not resolve the Python base runtime from '$Config'"
        }
        $RuntimeDirectory = $BaseHome
        $Paths.Add((Join-Path $BaseHome "python.exe"))
    }
    $Paths.Add($RuntimeDirectory)
    if (Test-Path -LiteralPath $RuntimeDirectory -PathType Container) {
        foreach ($Dll in (Get-ChildItem -LiteralPath $RuntimeDirectory -File -Filter "*.dll")) {
            if ($Dll.Name -like "python*.dll" -or $Dll.Name -like "vcruntime*.dll") {
                $Paths.Add($Dll.FullName)
            }
        }
    }
    return $Paths
}

function Assert-RemoteServiceInterpreter {
    param([Parameter(Mandatory = $true)][string]$Sid)

    $PathsToCheck = [System.Collections.Generic.List[string]]::new()
    $Descriptors = [System.Collections.Generic.List[byte[]]]::new()
    $ReadOnly = [System.Collections.Generic.List[bool]]::new()
    $Unreadable = [System.Collections.Generic.List[string]]::new()
    foreach ($Path in (Get-RemoteReadExecutePaths -Interpreter $Python)) {
        try {
            $Descriptors.Add((Get-Acl -LiteralPath $Path).GetSecurityDescriptorBinaryForm())
            $ReadOnly.Add((Split-Path -Leaf $Path) -eq "pyvenv.cfg")
            $PathsToCheck.Add($Path)
        } catch {
            $Unreadable.Add("$Path ($($_.Exception.Message))")
        }
    }
    if ($Descriptors.Count -gt 0) {
        Initialize-RemoteInterpreterAccessCheck
        $Allowed = [HashiRemoteInterpreterAccess]::Check($Sid, $Descriptors.ToArray(), $ReadOnly.ToArray())
        for ($Index = 0; $Index -lt $Allowed.Length; $Index++) {
            if (-not $Allowed[$Index]) { $Unreadable.Add($PathsToCheck[$Index]) }
        }
    }
    if ($Unreadable.Count -eq 0) { return }
    throw ("Remote service '$ServiceName' cannot read the interpreter it would run: " +
        ($Unreadable -join '; ') +
        ". Pass -Python with a runtime the service account can read before switching.")
}

function Grant-RemoteFileSystemAccess {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Sid,
        [Parameter(Mandatory = $true)][string]$Rights,
        [switch]$Inherit
    )

    if (-not (Test-Path -LiteralPath $Path)) {
        throw "Cannot grant '$Rights' on '$Path': it does not exist"
    }
    $Acl = Get-Acl -LiteralPath $Path
    # Replace this principal's explicit ACE instead of appending one, so a
    # second registration cannot stack duplicate grants.
    foreach ($Existing in @($Acl.GetAccessRules(
        $true, $false, [System.Security.Principal.SecurityIdentifier]
    ) | Where-Object {
        [string]$_.IdentityReference.Value -eq $Sid -and
        $_.AccessControlType -eq [System.Security.AccessControl.AccessControlType]::Allow
    })) {
        $Acl.RemoveAccessRule($Existing) | Out-Null
    }
    $Inheritance = if ($Inherit) {
        [System.Security.AccessControl.InheritanceFlags]"ContainerInherit, ObjectInherit"
    } else {
        [System.Security.AccessControl.InheritanceFlags]::None
    }
    $Rule = [System.Security.AccessControl.FileSystemAccessRule]::new(
        [System.Security.Principal.SecurityIdentifier]::new($Sid),
        [System.Security.AccessControl.FileSystemRights]$Rights,
        $Inheritance,
        [System.Security.AccessControl.PropagationFlags]::None,
        [System.Security.AccessControl.AccessControlType]::Allow
    )
    $Acl.AddAccessRule($Rule) | Out-Null
    Set-Acl -LiteralPath $Path -AclObject $Acl
}

function Set-RemoteRuntimeAccess {
    param([Parameter(Mandatory = $true)][string]$Sid)

    # Read + execute: a supervised start imports its package, its configuration
    # and its interpreter straight out of the instance home and code root.
    Grant-RemoteFileSystemAccess -Path $HashiRoot -Sid $Sid -Rights ReadAndExecute -Inherit
    if (-not $CodeRoot.Equals($HashiRoot, [StringComparison]::OrdinalIgnoreCase)) {
        Grant-RemoteFileSystemAccess -Path $CodeRoot -Sid $Sid -Rights ReadAndExecute -Inherit
    }
    # Write: exactly the two trees the running supervisor writes. The instance
    # root itself stays read-only for this identity - FILE_DELETE_CHILD there
    # would let peer terminal commands delete agents.json or config.yaml.
    $StateDir = Join-Path $HashiRoot "state"
    New-Item -ItemType Directory -Force -Path $StateDir | Out-Null
    Grant-RemoteFileSystemAccess -Path $StateDir -Sid $Sid -Rights Modify -Inherit
    Ensure-LogDir
    Grant-RemoteFileSystemAccess -Path $LogDir -Sid $Sid -Rights Modify -Inherit
    if (Test-Path -LiteralPath $LogPath -PathType Leaf) {
        # The supervisor log already exists on a host that ran the retired task;
        # name it explicitly so the first append never depends on propagation.
        Grant-RemoteFileSystemAccess -Path $LogPath -Sid $Sid -Rights Modify
    }
}

function Set-RemoteServiceStartMode {
    param([ValidateSet("auto", "manual", "disabled")][string]$Mode)
    # sc.exe spells manual start 'demand'; a restored definition must come back
    # with the mode it had, not with whichever mode is easiest to name.
    $Requested = switch ($Mode) {
        "auto" { "auto"; break }
        "manual" { "demand"; break }
        default { "disabled" }
    }
    $Expected = switch ($Mode) {
        "auto" { "Auto"; break }
        "manual" { "Manual"; break }
        default { "Disabled" }
    }
    & sc.exe config $ServiceName start= $Requested | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Remote service '$ServiceName' rejected the start mode '$Mode'"
    }
    $Installed = Get-CimInstance -ClassName Win32_Service -Filter "Name='$ServiceName'" -ErrorAction SilentlyContinue
    $Observed = if ($null -ne $Installed) { [string]$Installed.StartMode } else { "" }
    if (-not $Observed.Equals($Expected, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Remote service '$ServiceName' is '$Observed' instead of '$Expected'"
    }
}

function Install-RemoteServiceDefinition {
    param([Parameter(Mandatory = $true)][string]$CommandLine)

    Remove-RemoteServiceDefinition
    # Created disabled on purpose: until the account, the recovery policy and
    # the per-service SID are all verified, nothing may start this definition
    # at the next boot - least of all as the default LocalSystem account.
    New-Service `
        -Name $ServiceName `
        -BinaryPathName $CommandLine `
        -StartupType Disabled `
        -DisplayName "HASHI Remote ($($SupervisorIdentity.instance_id))" `
        -Description "HASHI Remote LAN supervisor for instance $($SupervisorIdentity.instance_id). Starts at boot without an interactive logon." | Out-Null
    Set-RemoteServiceAccount -UserId $ServicePrincipal.UserId
    Set-RemoteServiceRecovery
    Set-RemoteServiceSidType
}

function ConvertTo-RemoteStartMode {
    param([string]$StartupType)
    switch ($StartupType) {
        "Automatic" { return "auto" }
        "Manual" { return "manual" }
        default { return "disabled" }
    }
}

function Restore-RemoteServiceDefinition {
    param($Previous)
    # Best effort: a rejected replacement must not cost the host its previous
    # supervisor, and it must never leave a bootable half-configured one.
    Remove-RemoteServiceDefinition
    if ($null -eq $Previous) { return }
    # Rebuilt disabled for the same reason a fresh install is: the account and
    # the recovery policy are verified before any start mode comes back. A
    # rollback that SCM refuses halfway then leaves a definition it will not
    # start at boot, instead of the default LocalSystem one that New-Service
    # installs - the previous account is not restored by recreating the service.
    New-Service `
        -Name $ServiceName `
        -BinaryPathName $Previous.PathName `
        -StartupType Disabled `
        -DisplayName "HASHI Remote ($($SupervisorIdentity.instance_id))" `
        -Description "HASHI Remote LAN supervisor for instance $($SupervisorIdentity.instance_id). Starts at boot without an interactive logon." | Out-Null
    # New-Service already installs the default LocalSystem account, so only a
    # different previous account needs an explicit (and password-less) change.
    if ($Previous.StartName -and -not $Previous.StartName.Equals(
        "NT AUTHORITY\LocalSystem", [StringComparison]::OrdinalIgnoreCase
    ) -and -not $Previous.StartName.Equals(
        "LocalSystem", [StringComparison]::OrdinalIgnoreCase
    )) {
        Set-RemoteServiceAccount -UserId $Previous.StartName
    } elseif ($Previous.StartName) {
        # The account above is only what New-Service defaults to; the restored
        # definition has to keep the identity the SCM reported before.
        Assert-RemoteServiceAccount -UserId $Previous.StartName
    }
    Set-RemoteServiceRecovery
    Set-RemoteServiceSidType
    # Boot start comes last here too: nothing may start this definition until
    # every setting above has been read back.
    if ($Previous.WasRunning) {
        Set-RemoteServiceStartMode -Mode manual
        Start-Service -Name $ServiceName -ErrorAction Stop
        # The Remote service host reports Running once its listener is ready.
        if ([string](Get-RemoteService).Status -ne "Running") {
            throw "The previous Remote service did not return to Running in SCM"
        }
    }
    Set-RemoteServiceStartMode -Mode (ConvertTo-RemoteStartMode -StartupType $Previous.StartupType)
}

function Restore-RemoteServiceAfterFailure {
    param($Previous)

    try {
        Restore-RemoteServiceDefinition -Previous $Previous
    } catch {
        $Failure = $_.Exception.Message
        $Leftover = Get-RemoteService
        if ($null -eq $Leftover) {
            return " Restoring the previous registration also failed: $Failure. No Remote service definition is left behind."
        }
        return " Restoring the previous registration also failed: $Failure. Remote service '$ServiceName' is left '$($Leftover.StartType)' ($($Leftover.Status))."
    }
    if ($Previous.WasRunning) {
        return " The previous service definition was restored and the service is running in SCM."
    }
    return ""
}

function Remove-RemoteLegacyTask {
    $Existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -eq $Existing) {
        return $false
    }
    # A surviving logon-triggered task would start a second supervisor for this
    # instance as soon as someone logs on and compete for the same peer port.
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop
    return $true
}

function Start-RemoteSupervisor {
    if ($null -ne (Get-RemoteService)) {
        Start-Service -Name $ServiceName -ErrorAction Stop
        return
    }
    # A host that has not migrated yet still owns the logon-triggered task; the
    # cmdlet itself reports an unregistered task, exactly as before.
    Start-ScheduledTask -TaskName $TaskName
}

function Register-HashiRemoteSupervisor {
    param($Previous, $LegacyTask, [switch]$Activate)

    Ensure-LogDir
    $ResolvedPrincipal = Resolve-RemoteTaskPrincipal
    # The Remote supervisor runs as LocalService so it can start before logon;
    # the fixed actuator tasks keep the operator identity in $ResolvedPrincipal.
    # A switch keeps the previous supervisor registered until the new one answers
    # /health, so that supervisor's own principal has to keep reading the
    # credential it is still running on.
    $LegacyPrincipalSid = Get-RemoteTaskPrincipalSid $LegacyTask
    if ($null -ne $LegacyTask -and -not $LegacyPrincipalSid -and
        (Test-Path -LiteralPath (Join-Path $HashiRoot "secrets.json") -PathType Leaf)) {
        throw "Could not preserve credential access for the logon-triggered Remote task '$TaskName'"
    }
    if (-not (Test-Path -LiteralPath $ServiceEntry -PathType Leaf)) {
        throw "Missing Remote service entrypoint: $ServiceEntry"
    }
    $CommandLine = New-RemoteServiceCommandLine
    $PreflightBeforeInstall = $Activate -and $null -ne $Previous
    if ($PreflightBeforeInstall) {
        # The SID is stable across replacement of a service with the same name.
        # Grant the normal runtime access and check the interpreter while the
        # old definition is still available to serve requests.
        $ServiceSid = Get-RemoteServiceSid
        Set-RemoteRuntimeAccess -Sid $ServiceSid
        Assert-RemoteServiceInterpreter -Sid $ServiceSid
    }

    try {
        Install-RemoteServiceDefinition -CommandLine $CommandLine
        $InstancePrincipal = Get-RemoteRuntimePrincipal -ResolvedPrincipal $ResolvedPrincipal
        if (-not $PreflightBeforeInstall) {
            Set-RemoteRuntimeAccess -Sid $InstancePrincipal.Sid
            if ($Activate) {
                Assert-RemoteServiceInterpreter -Sid $InstancePrincipal.Sid
            }
        }
        Protect-RemoteCredentialAccess -Principal $InstancePrincipal -PreserveSid @($LegacyPrincipalSid)
        if (Test-Path -LiteralPath $RestartController -PathType Leaf) {
            try {
                & $RestartController ensure `
                    -HashiRoot $HashiRoot `
                    -CodeRoot $CodeRoot `
                    -Python $Python `
                    -TaskUserId $ResolvedPrincipal.UserId `
                    -TriggerUserId (Get-RemoteTriggerSid) `
                    -InstanceId $SupervisorIdentity.instance_id
            } catch {
                throw "Fixed instance lifecycle setup failed: $($_.Exception.Message)"
            }
        }
        # An activating service stays Manual until it passes /health. An untested
        # definition must not compete with the retained task at boot.
        $Mode = if ($Activate) { "manual" } else { "auto" }
        Set-RemoteServiceStartMode -Mode $Mode
    } catch {
        $Failure = $_.Exception.Message
        $Rollback = Restore-RemoteServiceAfterFailure -Previous $Previous
        throw "Remote service '$ServiceName' was not registered: $Failure.$Rollback"
    }
    if (-not $Activate) {
        Write-Host "Registered Remote service '$ServiceName' ($($ServicePrincipal.UserId), Automatic)"
    }
    Write-Host $CommandPreview
}

function Get-RemotePort {
    if ($Port) {
        return [int]$Port
    }
    if ($null -ne $SupervisorIdentity.remote_port) {
        return [int]$SupervisorIdentity.remote_port
    }
    $ConfigPath = Join-Path $HashiRoot "remote\config.yaml"
    if (Test-Path $ConfigPath) {
        $Match = Select-String -Path $ConfigPath -Pattern '^\s*port:\s*(\d+)' | Select-Object -First 1
        if ($Match -and $Match.Matches.Count -gt 0) {
            return [int]$Match.Matches[0].Groups[1].Value
        }
    }
    return 8766
}

function Get-RemoteUseTls {
    if ($NoTls -or $env:HASHI_REMOTE_NO_TLS -eq "1") {
        return $false
    }
    $ConfigPath = Join-Path $HashiRoot "remote\config.yaml"
    if (Test-Path $ConfigPath) {
        $Match = Select-String -Path $ConfigPath -Pattern '^\s*use_tls:\s*(true|false|yes|no|1|0)\s*(?:#.*)?$' |
            Select-Object -First 1
        if ($Match -and $Match.Matches.Count -gt 0) {
            return $Match.Matches[0].Groups[1].Value -match '^(?i:true|yes|1)$'
        }
    }
    return $true
}

function Get-RemoteHealthProbe {
    param([int]$EffectivePort)

    $Schemes = if (Get-RemoteUseTls) { @("https", "http") } else { @("http") }
    $LastError = $null
    foreach ($Scheme in $Schemes) {
        $Uri = "${Scheme}://127.0.0.1:$EffectivePort/health"
        $PreviousCertificateCallback = [System.Net.ServicePointManager]::ServerCertificateValidationCallback
        try {
            if ($Scheme -eq "https") {
                # The bundled Remote certificate is local and self-signed. This
                # callback is scoped to this short-lived controller process and
                # the loopback health URL only.
                [System.Net.ServicePointManager]::ServerCertificateValidationCallback = { $true }
            }
            $Health = Invoke-RestMethod -Method Get -Uri $Uri -TimeoutSec 2
            return [PSCustomObject]@{
                Health = $Health
                Uri = $Uri
                Error = $null
            }
        } catch {
            $LastError = $_.Exception.Message
        } finally {
            [System.Net.ServicePointManager]::ServerCertificateValidationCallback = $PreviousCertificateCallback
        }
    }
    return [PSCustomObject]@{
        Health = $null
        Uri = $null
        Error = $LastError
    }
}

function Get-RemoteHealthAcceptance {
    param($Probe)

    $Health = if ($null -ne $Probe) { $Probe.Health } else { $null }
    if ($null -eq $Health) {
        return [PSCustomObject]@{
            Accepted = $false
            Mode = "unreachable"
            Reason = if ($Probe -and $Probe.Error) { $Probe.Error } else { "Remote health is unreachable" }
        }
    }
    $ActualInstance = [string]$Health.instance.instance_id
    if (-not $ActualInstance.Equals(
        [string]$SupervisorIdentity.instance_id,
        [System.StringComparison]::OrdinalIgnoreCase
    )) {
        return [PSCustomObject]@{
            Accepted = $false
            Mode = "wrong_instance"
            Reason = "Health endpoint belongs to '$ActualInstance', not '$($SupervisorIdentity.instance_id)'"
        }
    }

    $Discovery = $Health.discovery
    if ($null -eq $Discovery) {
        return [PSCustomObject]@{
            Accepted = $false
            Mode = "discovery_unavailable"
            Reason = "Remote health did not expose discovery state"
        }
    }
    $Backends = @($Discovery.backends)
    $Advertising = $Backends.Count -gt 0 -and
        @($Backends | Where-Object { $_.advertising -ne $true }).Count -eq 0
    $Browsing = $Backends.Count -gt 0 -and
        @($Backends | Where-Object { $_.browsing -ne $true }).Count -eq 0
    $State = [string]$Discovery.state
    $Readiness = [string]$Discovery.readiness
    $TrustState = [string]$Discovery.trust_state
    $PeerCount = [int]($Discovery.peer_count)
    $TrustedPeerCount = [int]($Discovery.trusted_peer_count)
    if ([string]$Health.status -ne "ready" -or $Readiness -ne "ready" -or -not $Advertising -or -not $Browsing) {
        return [PSCustomObject]@{
            Accepted = $false
            Mode = if ($State) { $State } else { "degraded" }
            Reason = "discovery is not ready (state=$State advertising=$Advertising browsing=$Browsing)"
        }
    }
    if ($PeerCount -eq 0 -and $TrustState -eq "no_peers" -and $State -eq "ready_empty") {
        return [PSCustomObject]@{
            Accepted = $true
            Mode = "ready_empty"
            Reason = "advertising and browsing are ready; no peer is currently visible"
        }
    }
    if ($TrustedPeerCount -gt 0 -and $TrustState -eq "accepted" -and $State -eq "ready") {
        return [PSCustomObject]@{
            Accepted = $true
            Mode = "trusted_peer"
            Reason = "$TrustedPeerCount trusted peer handshake(s) accepted"
        }
    }
    if ($PeerCount -gt 0 -and $TrustedPeerCount -eq 0 -and $TrustState -eq "rejected") {
        # Rejecting foreign advertisements does not disable this local service.
        # The ready listener, instance identity and discovery backends above are
        # still required. Peer authentication remains rejected and visible.
        return [PSCustomObject]@{
            Accepted = $true
            Mode = "local_ready_untrusted_peers"
            Reason = "0 trusted peers accepted; untrusted peers remain rejected; local service is ready"
        }
    }
    return [PSCustomObject]@{
        Accepted = $false
        Mode = if ($TrustState) { $TrustState } else { "trust_unknown" }
        Reason = "peer discovery has no accepted trusted handshake (peers=$PeerCount trusted=$TrustedPeerCount trust=$TrustState)"
    }
}

function Wait-RemoteHealthAcceptance {
    param([int]$EffectivePort)

    $LastAcceptance = $null
    # The HTTP listener can become reachable before mDNS discovery and trusted
    # peer handshakes settle. Allow a bounded 30-second adoption window instead
    # of reporting a false failure after the old six-second probe window.
    $MaxAttempts = 120
    for ($Attempt = 0; $Attempt -lt $MaxAttempts; $Attempt++) {
        $Probe = Get-RemoteHealthProbe -EffectivePort $EffectivePort
        $Acceptance = Get-RemoteHealthAcceptance -Probe $Probe
        if ($Acceptance.Accepted) {
            Write-Host "Remote startup accepted: $($Acceptance.Mode) - $($Acceptance.Reason)"
            return $Acceptance
        }
        $LastAcceptance = $Acceptance
        if ($Attempt -lt ($MaxAttempts - 1)) {
            Start-Sleep -Milliseconds 250
        }
    }
    $Reason = if ($LastAcceptance) { $LastAcceptance.Reason } else { "health unavailable" }
    throw "Remote startup acceptance failed: $Reason"
}

function Test-OwnedRemoteCommandLine {
    param([string]$CommandLine)

    if ([string]::IsNullOrWhiteSpace($CommandLine)) {
        return $false
    }
    $isRemote = $CommandLine -match '(?i)(^|\s)-m\s+remote(\s|$)'
    $isTaskRunner = $CommandLine -match [regex]::Escape($TaskRunner)
    if (-not ($isRemote -or $isTaskRunner)) {
        return $false
    }
    if ($CommandLine -notmatch '(?i)(?:--hashi-root|-HashiRoot)\s+(?:"([^"]+)"|(\S+))') {
        return $false
    }
    $Candidate = if ($matches[1]) { $matches[1] } else { $matches[2] }
    try {
        $Resolved = ([System.IO.Path]::GetFullPath($Candidate)).TrimEnd('\')
    } catch {
        return $false
    }
    return $Resolved.Equals(
        ([System.IO.Path]::GetFullPath($HashiRoot)).TrimEnd('\'),
        [System.StringComparison]::OrdinalIgnoreCase
    )
}

function Get-OwnedRemoteProcesses {
    return @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        [int]$_.ProcessId -ne $PID -and (Test-OwnedRemoteCommandLine ([string]$_.CommandLine))
    })
}

function Stop-OwnedRemoteProcesses {
    param([int]$GraceSeconds = 3)

    for ($i = 0; $i -lt ($GraceSeconds * 4); $i++) {
        if (@(Get-OwnedRemoteProcesses).Count -eq 0) {
            return $true
        }
        Start-Sleep -Milliseconds 250
    }

    # Task Scheduler can report Ready after Stop-ScheduledTask while the runner's
    # native child remains alive. Match the exact --hashi-root and retire only
    # that instance's Python/runner chain. Windows can keep a force-terminated
    # Python shim visible through CIM for several seconds, so poll for a bounded
    # 15 seconds instead of reporting a false restart failure immediately.
    $ForcePollAttempts = 15 * 4
    for ($attempt = 0; $attempt -lt $ForcePollAttempts; $attempt++) {
        $Owned = @(Get-OwnedRemoteProcesses)
        if ($Owned.Count -eq 0) {
            return $true
        }
        $Owned | Sort-Object `
            @{ Expression = { if ([string]$_.Name -match '(?i)^python') { 0 } else { 1 } }; Ascending = $true }, `
            @{ Expression = 'ProcessId'; Descending = $true } | ForEach-Object {
            Stop-Process -Id ([int]$_.ProcessId) -Force -ErrorAction SilentlyContinue
        }
        Start-Sleep -Milliseconds 250
    }
    return @(Get-OwnedRemoteProcesses).Count -eq 0
}

function Stop-RemoteSupervisor {
    if ($null -ne (Get-RemoteService)) {
        Stop-Service -Name $ServiceName -Force -ErrorAction SilentlyContinue
    } else {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    }
    if (-not (Stop-OwnedRemoteProcesses)) {
        throw "Remote processes for '$HashiRoot' did not stop"
    }
}

function Get-RemoteFirewallRuleNames {
    param([string]$InstanceId, [int]$EffectivePort)
    $SafeInstance = ([string]$InstanceId).Trim()
    return [PSCustomObject]@{
        Tcp = "HashiRemote_${SafeInstance}_TCP_${EffectivePort}"
        Mdns = "HashiRemote_mDNS_UDP_5353"
    }
}

function Get-StaleRemoteTcpRuleNames {
    param([string]$InstanceId, [string]$CurrentName)
    $Prefix = "HashiRemote_$(([string]$InstanceId).Trim())_TCP_"
    return @(
        Get-NetFirewallRule -PolicyStore ActiveStore -Name "$Prefix*" -ErrorAction SilentlyContinue |
            ForEach-Object { $_.Name } |
            Where-Object { $_ -and $_ -ne $CurrentName }
    )
}

function Test-RemotePortSpecCovers {
    param([string]$PortSpec, [int]$EffectivePort)
    if ([string]::IsNullOrWhiteSpace($PortSpec)) { return $false }
    if ($PortSpec -eq "Any") { return $true }
    foreach ($Part in @($PortSpec -split ",")) {
        $Range = $Part.Trim()
        if ($Range -eq "$EffectivePort") { return $true }
        if ($Range -match '^(\d+)\s*-\s*(\d+)$') {
            $Low = [int]$Matches[1]
            $High = [int]$Matches[2]
            if ($EffectivePort -ge $Low -and $EffectivePort -le $High) { return $true }
        }
    }
    return $false
}

function Test-RemotePortSpecExact {
    param([string]$PortSpec, [int]$EffectivePort)
    # Exact-configuration check for HASHI-owned Allow rules only. A range or
    # "Any" may legitimately COVER the port for Block-rule evidence, but the
    # narrow HASHI template requires the exact single port. An Allow rule
    # exposing "Any" or a whole range is never reported as correctly
    # configured merely because it happens to include the Remote port.
    if ([string]::IsNullOrWhiteSpace($PortSpec)) { return $false }
    $Parts = @($PortSpec -split "[, ]+" | ForEach-Object { $_.Trim() } | Where-Object { $_ })
    if ($Parts.Count -eq 0) { return $false }
    foreach ($Part in $Parts) {
        if ($Part -match '^\d+\s*-\s*\d+$') {
            # A port range is never the narrow single-port configuration.
            return $false
        }
        if ($Part -ne "$EffectivePort") {
            # "Any", a wrong port, or an unrelated value are all non-compliant.
            return $false
        }
    }
    return $true
}

function Test-RemoteGpoTrue {
    param($Value)
    # Windows PowerShell 5.1 NetSecurity cmdlets expose Enabled / AllowLocalFirewallRules
    # as GpoBoolean enums (True/False/NotConfigured). A bare [bool] cast treats
    # NotConfigured as $true and would misreport unconfigured policy as enforced.
    # Compare the canonical string form instead; plain booleans and strings from
    # test stubs follow the same rule ('True' is the only true value).
    return ([string]$Value).Trim() -eq 'True'
}

function Convert-RemoteGpoStringList {
    param($Value)
    # Profile/Direction/Action are enum-valued in PS 5.1 (GpoProfile/GpoDirection/
    # GpoAction) and plain strings in later shells and stubs. Render canonical
    # names so every downstream -eq / -notin comparison is type-stable.
    # A multi-profile rule surfaces as a flags enum or a combined string such
    # as "Domain, Private"; those must be split into individual tokens or a
    # valid Domain/Private rule would be falsely reported as mismatched.
    # Unknown/unreadable values are preserved verbatim so downstream checks
    # report them as non-compliant evidence instead of inventing a green.
    $Names = @(
        foreach ($Item in @($Value)) {
            foreach ($Part in ([string]$Item) -split '[,\s]+') {
                $Trimmed = $Part.Trim()
                if ($Trimmed) { $Trimmed }
            }
        }
    )
    return $Names
}
function Get-RemoteFirewallDiagnostics {
    param([int]$EffectivePort, [string]$InstanceId, [string]$ListenerProcessPath = "")

    $Diagnostics = [ordered]@{
        state = "unknown"
        reason_code = "firewall_policy_unverified"
        effective_policy_checked = $false
        tcp_rule = $null
        tcp_rule_issues = @()
        mdns_rule = $null
        mdns_rule_issues = @()
        profiles = @()
        explicit_block_evidence = @()
        local_rules_ignored_by_policy = $false
        legacy_rule_matches = @()
    }

    if (-not (Get-Command Get-NetFirewallRule -ErrorAction SilentlyContinue)) {
        $Diagnostics.reason_code = "diagnostics_unavailable"
        return $Diagnostics
    }

    $Names = Get-RemoteFirewallRuleNames -InstanceId $InstanceId -EffectivePort $EffectivePort
    try {
        $Rules = @(Get-NetFirewallRule -PolicyStore ActiveStore -ErrorAction Stop)
        $Profiles = @(Get-NetFirewallProfile -PolicyStore ActiveStore -ErrorAction SilentlyContinue)
    } catch {
        # Privileged observations are unavailable (rights, policy or module).
        # Never invent a green or red from a failed read.
        $Diagnostics.reason_code = "diagnostics_unavailable"
        return $Diagnostics
    }
    $Diagnostics.effective_policy_checked = $true

    # Legacy DisplayName matches are diagnostic context only, never ownership.
    $Diagnostics.legacy_rule_matches = @(
        $Rules | Where-Object {
            $_.DisplayName -match "Hashi|Remote|Python" -and
            [string]$_.Name -notin @($Names.Tcp, $Names.Mdns)
        } | Select-Object -ExpandProperty DisplayName
    )

    # ── Owned TCP rule ──────────────────────────────────────────────
    $TcpRule = @($Rules | Where-Object { $_.Name -eq $Names.Tcp })
    $TcpIssues = @()
    if ($TcpRule.Count -eq 1) {
        $Rule = $TcpRule[0]
        $PortFilter = Get-NetFirewallPortFilter -AssociatedNetFirewallRule $Rule -ErrorAction SilentlyContinue
        $AddressFilter = Get-NetFirewallAddressFilter -AssociatedNetFirewallRule $Rule -ErrorAction SilentlyContinue
        $Annotation = $null
        $Description = [string]$Rule.Description
        if ($Description) {
            try { $Annotation = $Description | ConvertFrom-Json } catch { }
        }
        if ([string]$Rule.Direction -ne "Inbound") { $TcpIssues += "direction_not_inbound" }
        if ([string]$Rule.Action -ne "Allow") { $TcpIssues += "action_not_allow" }
        if (-not (Test-RemoteGpoTrue $Rule.Enabled)) { $TcpIssues += "rule_disabled" }
        if (@(Convert-RemoteGpoStringList $Rule.Profile | Where-Object { $_ -notin @("Domain", "Private") }).Count -gt 0) {
            $TcpIssues += "profile_includes_public_or_any"
        }
        if ($null -ne $PortFilter) {
            if ([string]$PortFilter.Protocol -ne "TCP") { $TcpIssues += "protocol_not_tcp" }
            # Owned Allow rules must match the exact narrow template; a range
            # or "Any" that merely covers the port is not compliant here.
            if (-not (Test-RemotePortSpecExact -PortSpec ([string]$PortFilter.LocalPort) -EffectivePort $EffectivePort)) {
                $TcpIssues += "port_mismatch"
            }
        } else {
            $TcpIssues += "port_filter_unreadable"
        }
        if ($null -ne $AddressFilter) {
            if ([string]$AddressFilter.RemoteAddress -notin @("LocalSubnet", "LocalSubnet4", "LocalSubnet6")) {
                $TcpIssues += "remote_address_not_local_subnet"
            }
        } else {
            $TcpIssues += "address_filter_unreadable"
        }
        if ($Annotation) {
            if ([string]$Annotation.purpose -ne "hashi-remote-msi-tcp") { $TcpIssues += "ownership_annotation_unexpected" }
        } else {
            $TcpIssues += "ownership_annotation_missing"
        }
        $Diagnostics.tcp_rule = [ordered]@{
            name = $Names.Tcp
            present = $true
            enabled = (Test-RemoteGpoTrue $Rule.Enabled)
            action = [string]$Rule.Action
            profile = @(Convert-RemoteGpoStringList $Rule.Profile)
            local_port = if ($null -ne $PortFilter) { [string]$PortFilter.LocalPort } else { "" }
            remote_address = if ($null -ne $AddressFilter) { [string]$AddressFilter.RemoteAddress } else { "" }
            issues = @($TcpIssues)
        }
    } else {
        $TcpIssues += "rule_missing"
        $Diagnostics.tcp_rule = [ordered]@{
            name = $Names.Tcp
            present = $false
            enabled = $false
            action = ""
            profile = @()
            local_port = ""
            remote_address = ""
            issues = @($TcpIssues)
        }
    }
    $Diagnostics.tcp_rule_issues = @($TcpIssues)

    # ── Owned host-shared mDNS rule ─────────────────────────────────
    $MdnsRule = @($Rules | Where-Object { $_.Name -eq $Names.Mdns })
    $MdnsIssues = @()
    if ($MdnsRule.Count -eq 1) {
        $Rule = $MdnsRule[0]
        $PortFilter = Get-NetFirewallPortFilter -AssociatedNetFirewallRule $Rule -ErrorAction SilentlyContinue
        $AddressFilter = Get-NetFirewallAddressFilter -AssociatedNetFirewallRule $Rule -ErrorAction SilentlyContinue
        $Annotation = $null
        $Description = [string]$Rule.Description
        if ($Description) {
            try { $Annotation = $Description | ConvertFrom-Json } catch { }
        }
        if (-not (Test-RemoteGpoTrue $Rule.Enabled)) { $MdnsIssues += "rule_disabled" }
        if ([string]$Rule.Action -ne "Allow") { $MdnsIssues += "action_not_allow" }
        if ([string]$Rule.Direction -ne "Inbound") { $MdnsIssues += "direction_not_inbound" }
        if (@(Convert-RemoteGpoStringList $Rule.Profile | Where-Object { $_ -notin @("Domain", "Private") }).Count -gt 0) {
            $MdnsIssues += "profile_includes_public_or_any"
        }
        if ($null -ne $PortFilter) {
            if ([string]$PortFilter.Protocol -ne "UDP") { $MdnsIssues += "protocol_not_udp" }
            # Same exact-template rule as the TCP Allow rule: UDP and exactly
            # port 5353. "Any" or a covering range is not compliant.
            if (-not (Test-RemotePortSpecExact -PortSpec ([string]$PortFilter.LocalPort) -EffectivePort 5353)) {
                $MdnsIssues += "port_mismatch"
            }
        } else {
            $MdnsIssues += "port_filter_unreadable"
        }
        if ($null -ne $AddressFilter) {
            if ([string]$AddressFilter.RemoteAddress -notin @("LocalSubnet", "LocalSubnet4", "LocalSubnet6")) {
                $MdnsIssues += "remote_address_not_local_subnet"
            }
        } else {
            $MdnsIssues += "address_filter_unreadable"
        }
        if ($Annotation) {
            if ([string]$Annotation.purpose -ne "hashi-remote-mdns-udp-5353") { $MdnsIssues += "ownership_annotation_unexpected" }
        } else {
            $MdnsIssues += "ownership_annotation_missing"
        }
        $Diagnostics.mdns_rule = [ordered]@{
            name = $Names.Mdns
            present = $true
            enabled = (Test-RemoteGpoTrue $Rule.Enabled)
            action = [string]$Rule.Action
            profile = @(Convert-RemoteGpoStringList $Rule.Profile)
            local_port = if ($null -ne $PortFilter) { [string]$PortFilter.LocalPort } else { "" }
            remote_address = if ($null -ne $AddressFilter) { [string]$AddressFilter.RemoteAddress } else { "" }
            issues = @($MdnsIssues)
        }
    } else {
        $MdnsIssues += "owned_rule_missing"
        $Diagnostics.mdns_rule = [ordered]@{
            name = $Names.Mdns
            present = $false
            enabled = $false
            action = ""
            profile = @()
            local_port = ""
            remote_address = ""
            issues = @($MdnsIssues)
        }
    }
    $Diagnostics.mdns_rule_issues = @($MdnsIssues)

    # ── Effective profile policy (ActiveStore) ─────────────────────
    foreach ($Profile in $Profiles) {
        $AllowLocal = $null
        if ($null -ne $Profile.AllowLocalFirewallRules -and
            [string]$Profile.AllowLocalFirewallRules -ne 'NotConfigured') {
            # An explicitly configured value is authoritative; NotConfigured is
            # deliberately reported as null, never as an invented true/false.
            $AllowLocal = (Test-RemoteGpoTrue $Profile.AllowLocalFirewallRules)
        }
        $Diagnostics.profiles += [ordered]@{
            name = [string]$Profile.Name
            enabled = (Test-RemoteGpoTrue $Profile.Enabled)
            default_inbound_action = [string]$Profile.DefaultInboundAction
            allow_local_firewall_rules = $AllowLocal
        }
        if ((Test-RemoteGpoTrue $Profile.Enabled) -and $AllowLocal -eq $false) {
            $Diagnostics.local_rules_ignored_by_policy = $true
        }
    }

    # ── Explicit Block evidence (only with matching effective policy) ─
    # A per-program Block rule only counts when it targets the actual listener
    # executable; port rules without a program restriction cover every owner.
    foreach ($Rule in @($Rules | Where-Object { [string]$_.Direction -eq "Inbound" -and (Test-RemoteGpoTrue $_.Enabled) -and [string]$_.Action -eq "Block" })) {
        $PortFilter = Get-NetFirewallPortFilter -AssociatedNetFirewallRule $Rule -ErrorAction SilentlyContinue
        if ($null -eq $PortFilter -or -not (Test-RemotePortSpecCovers -PortSpec ([string]$PortFilter.LocalPort) -EffectivePort $EffectivePort)) {
            continue
        }
        $AppFilter = Get-NetFirewallApplicationFilter -AssociatedNetFirewallRule $Rule -ErrorAction SilentlyContinue
        $Program = if ($null -ne $AppFilter) { [string]$AppFilter.Program } else { "" }
        $AppliesToListener = $true
        if ($Program) {
            if ([string]::IsNullOrWhiteSpace($ListenerProcessPath)) {
                # A program-restricted rule with an unknown listener path is
                # reported as unverified context, not as proof.
                $AppliesToListener = $false
            } else {
                try {
                    $AppliesToListener = ([System.IO.Path]::GetFullPath($Program)).Equals(
                        ([System.IO.Path]::GetFullPath($ListenerProcessPath)),
                        [System.StringComparison]::OrdinalIgnoreCase)
                } catch {
                    $AppliesToListener = $false
                }
            }
        }
        if (-not $AppliesToListener) { continue }
        $Diagnostics.explicit_block_evidence += [ordered]@{
            name = [string]$Rule.Name
            display_name = [string]$Rule.DisplayName
            local_port = [string]$PortFilter.LocalPort
            program = $Program
            profile = @(Convert-RemoteGpoStringList $Rule.Profile)
        }
    }

    # ── Derive state + reason code ─────────────────────────────────
    if ($Diagnostics.explicit_block_evidence.Count -gt 0) {
        $Diagnostics.state = "degraded"
        $Diagnostics.reason_code = "firewall_explicitly_blocked"
    } elseif ($Diagnostics.local_rules_ignored_by_policy) {
        $Diagnostics.state = "degraded"
        $Diagnostics.reason_code = "firewall_local_rules_ignored_by_policy"
    } elseif ($Diagnostics.tcp_rule.present -and $Diagnostics.tcp_rule.enabled -and $TcpIssues.Count -eq 0) {
        $Diagnostics.state = "ok"
        $Diagnostics.reason_code = ""
    } elseif ($Diagnostics.tcp_rule.present -and -not $Diagnostics.tcp_rule.enabled) {
        $Diagnostics.state = "degraded"
        $Diagnostics.reason_code = "firewall_rule_disabled"
    } elseif ($Diagnostics.tcp_rule.present) {
        $Diagnostics.state = "degraded"
        if ($TcpIssues -contains "port_mismatch") { $Diagnostics.reason_code = "firewall_rule_port_mismatch" }
        elseif ($TcpIssues -contains "remote_address_not_local_subnet") { $Diagnostics.reason_code = "firewall_remote_address_mismatch" }
        elseif ($TcpIssues -contains "profile_includes_public_or_any") { $Diagnostics.reason_code = "firewall_profile_mismatch" }
        else { $Diagnostics.reason_code = "firewall_rule_missing" }
    } else {
        $Diagnostics.state = "degraded"
        $Diagnostics.reason_code = "firewall_rule_missing"
    }
    return $Diagnostics
}

function Get-RemoteListenerDiagnostics {
    param([int]$EffectivePort, [bool]$HealthReachable = $false)

    $Diagnostics = [ordered]@{
        state = "unknown"
        reason_code = "diagnostics_unavailable"
        listeners = @()
    }
    if (-not (Get-Command Get-NetTCPConnection -ErrorAction SilentlyContinue)) {
        if ($HealthReachable) {
            # The local probe already proves a working listener.
            $Diagnostics.state = "ok"
            $Diagnostics.reason_code = ""
        } else {
            $Diagnostics.state = "degraded"
            $Diagnostics.reason_code = "remote_process_down"
        }
        return $Diagnostics
    }
    $Rows = @(Get-NetTCPConnection -LocalPort $EffectivePort -State Listen -ErrorAction SilentlyContinue)
    if ($Rows.Count -eq 0) {
        if ($HealthReachable) {
            $Diagnostics.state = "ok"
            $Diagnostics.reason_code = ""
        } else {
            $Diagnostics.state = "degraded"
            $Diagnostics.reason_code = "remote_process_down"
        }
        return $Diagnostics
    }
    $Owned = $false
    $Wildcard = $false
    $Routable = $false
    foreach ($Row in $Rows) {
        $Address = [string]$Row.LocalAddress
        $ListenerPid = [int]$Row.OwningProcess
        $ProcessName = ""
        $ExecutablePath = ""
        $OwnedProcess = $false
        if ($ListenerPid -gt 0) {
            try {
                $Proc = Get-Process -Id $ListenerPid -ErrorAction SilentlyContinue
                if ($Proc) { $ProcessName = [string]$Proc.ProcessName }
            } catch { }
            try {
                $Cim = Get-CimInstance Win32_Process -Filter "ProcessId = $ListenerPid" -ErrorAction SilentlyContinue
                if ($Cim) {
                    $OwnedProcess = Test-OwnedRemoteCommandLine ([string]$Cim.CommandLine)
                    $ExecutablePath = [string]$Cim.ExecutablePath
                }
            } catch { }
        }
        if ($OwnedProcess) { $Owned = $true }
        if ($Address -in @("0.0.0.0", "::", "[::]")) { $Wildcard = $true }
        if ($Address -notin @("127.0.0.1", "::1", "0.0.0.0", "::", "[::]")) { $Routable = $true }
        $Diagnostics.listeners += [ordered]@{
            address = $Address
            port = [int]$Row.LocalPort
            pid = $ListenerPid
            process_name = $ProcessName
            executable_path = $ExecutablePath
            owned = $OwnedProcess
        }
    }
    if (-not $Owned) {
        $Diagnostics.state = "degraded"
        $Diagnostics.reason_code = "port_owned_by_other_process"
    } elseif ($Wildcard -or $Routable) {
        $Diagnostics.state = "ok"
        $Diagnostics.reason_code = ""
    } else {
        # Only loopback listeners: LAN hosts cannot reach this Remote.
        $Diagnostics.state = "degraded"
        $Diagnostics.reason_code = "loopback_only_bind"
    }
    return $Diagnostics
}

function Get-RemoteMdnsDiagnostics {
    param($Health, $FirewallDiagnostics)

    $Diagnostics = [ordered]@{
        advertising = "unknown"
        browsing = "unknown"
        external_visibility = "unknown"
        rule_present = [bool]($null -ne $FirewallDiagnostics -and $FirewallDiagnostics.mdns_rule.present -and $FirewallDiagnostics.mdns_rule.enabled)
        rule_issues = @()
        last_errors = @()
    }
    if ($null -ne $FirewallDiagnostics) { $Diagnostics.rule_issues = @($FirewallDiagnostics.mdns_rule_issues) }
    if ($null -ne $Health -and $null -ne $Health.discovery) {
        $Backends = @($Health.discovery.backends)
        if ($Backends.Count -gt 0) {
            $AdvOk = @($Backends | Where-Object { $_.advertising -ne $true }).Count -eq 0
            $BrwOk = @($Backends | Where-Object { $_.browsing -ne $true }).Count -eq 0
            $Diagnostics.advertising = if ($AdvOk) { "ok" } else { "degraded" }
            $Diagnostics.browsing = if ($BrwOk) { "ok" } else { "degraded" }
        }
        $Diagnostics.last_errors = @($Backends | Where-Object { $_.last_error } | ForEach-Object { "$($_.backend): $($_.last_error)" })
    }
    return $Diagnostics
}

function Push-RemoteLanReadinessReport {
    param($Snapshot, [int]$EffectivePort, [bool]$UseTls)

    $Schemes = if ($UseTls) { @("https") } else { @("http") }
    $Body = $Snapshot | ConvertTo-Json -Depth 10 -Compress
    $LastError = $null
    foreach ($Scheme in $Schemes) {
        $Uri = "${Scheme}://127.0.0.1:${EffectivePort}/lan-readiness/report"
        $PreviousCallback = [System.Net.ServicePointManager]::ServerCertificateValidationCallback
        try {
            if ($Scheme -eq "https") {
                # Scoped to this short-lived controller process and loopback only.
                [System.Net.ServicePointManager]::ServerCertificateValidationCallback = { $true }
            }
            $Response = Invoke-RestMethod -Method Post -Uri $Uri -ContentType "application/json" -Body $Body -TimeoutSec 4
            return [PSCustomObject]@{ pushed = $true; uri = $Uri; ok = [bool]$Response.ok; error = $null }
        } catch {
            $LastError = $_.Exception.Message
        } finally {
            [System.Net.ServicePointManager]::ServerCertificateValidationCallback = $PreviousCallback
        }
    }
    return [PSCustomObject]@{ pushed = $false; uri = $null; ok = $false; error = $LastError }
}

function Get-RemoteFirewallRuleAnnotation {
    param(
        [ValidateSet("tcp", "mdns")] [string]$Purpose,
        [string]$InstanceId,
        [int]$EffectivePort,
        [string[]]$ExtraInstances = @()
    )
    if ($Purpose -eq "tcp") {
        return ([ordered]@{
            purpose = "hashi-remote-msi-tcp"
            instance_id = $InstanceId
            port = $EffectivePort
            hashi_root = $HashiRoot
        } | ConvertTo-Json -Compress)
    }
    return ([ordered]@{
        purpose = "hashi-remote-mdns-udp-5353"
        instances = @(@($ExtraInstances) + @($InstanceId) | Where-Object { $_ } | Select-Object -Unique)
    } | ConvertTo-Json -Compress)
}

function Assert-RemoteScopedProfiles {
    # Mirrors the Python invariant in remote/api/firewall_policy.py: a HASHI
    # Remote rule may only ever ride the Domain and Private profiles. Public,
    # Any/All, an empty list (Windows reads that as every profile) and unknown
    # names are refused so a network switch can never widen access.
    param([string[]]$Profiles = @(), [string]$Policy = "")

    if (-not $Profiles -or $Profiles.Count -eq 0) {
        throw "firewall_scope_has_no_profile:$Policy"
    }
    foreach ($Profile in $Profiles) {
        $Clean = ([string]$Profile).Trim()
        if ($Clean -eq "" -or @("Public", "Any", "All") -contains $Clean) {
            throw "firewall_scope_would_expose_public:${Clean}:$Policy"
        }
        if (@("Domain", "Private") -notcontains $Clean) {
            throw "firewall_scope_unknown_profile:${Clean}:$Policy"
        }
    }
}

function Get-RemoteDeclaredFirewallPolicy {
    # Policy lives beside the instance so the CLI and the API agree on one file.
    param([string]$HashiRoot)

    if (-not $HashiRoot) { return "trusted_lan" }
    $Path = Join-Path (Join-Path $HashiRoot "remote") "firewall_policy.json"
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return "trusted_lan" }
    try {
        $Parsed = Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json
        $Declared = ([string]$Parsed.policy).Trim().ToLower()
        if (@("manual", "trusted_lan", "strict_paired") -contains $Declared) { return $Declared }
    } catch { }
    return "trusted_lan"
}

function Set-RemoteDeclaredFirewallPolicy {
    param([string]$HashiRoot, [string]$Policy)

    if (-not $HashiRoot) { throw "HashiRoot is required to store the firewall policy" }
    $Clean = ([string]$Policy).Trim().ToLower()
    if (@("manual", "trusted_lan", "strict_paired") -notcontains $Clean) {
        throw "Invalid firewall policy: $Policy"
    }
    $Dir = Join-Path $HashiRoot "remote"
    New-Item -ItemType Directory -Force -Path $Dir | Out-Null
    $Path = Join-Path $Dir "firewall_policy.json"
    $Json = [PSCustomObject]@{
        schema_version = 1
        policy = $Clean
        updated_at = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000
    } | ConvertTo-Json
    # UTF-8 without a BOM: the server reads this file, and a BOM made it look
    # unreadable, which must never be mistaken for the default policy.
    $TempPath = "$Path.tmp-$PID"
    [IO.File]::WriteAllText($TempPath, $Json, (New-Object System.Text.UTF8Encoding($false)))
    # Windows PowerShell's Move-Item -Force removes the destination before the
    # move, and .NET's File.Replace falls back to that same delete-then-move
    # when ReplaceFile is refused, so neither is safe for a concurrent reader.
    # MoveFileEx replaces the directory entry in one step; the first write is a
    # same-volume move. A reader holding the old file without delete sharing
    # refuses the swap for a moment, so retry briefly instead of widening it.
    if (-not ('Hashi.AtomicPolicyFile' -as [type])) {
        Add-Type -Namespace Hashi -Name AtomicPolicyFile -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("kernel32.dll", CharSet = System.Runtime.InteropServices.CharSet.Unicode, SetLastError = true)]
private static extern bool MoveFileEx(string existingFile, string newFile, int flags);
public static void Replace(string source, string target) {
    const int ReplaceExisting = 1;
    const int WriteThrough = 8;
    if (!MoveFileEx(source, target, ReplaceExisting | WriteThrough)) {
        throw new System.IO.IOException("MoveFileEx failed: " + System.Runtime.InteropServices.Marshal.GetLastWin32Error());
    }
}
'@
    }
    $Attempt = 0
    while ($true) {
        try {
            if ([IO.File]::Exists($Path)) {
                [Hashi.AtomicPolicyFile]::Replace($TempPath, $Path)
            } else {
                [IO.File]::Move($TempPath, $Path)
            }
            break
        } catch [System.IO.IOException] {
            $Attempt++
            if ($Attempt -ge 40) {
                Remove-Item -LiteralPath $TempPath -Force -ErrorAction SilentlyContinue
                throw
            }
            Start-Sleep -Milliseconds 25
        } catch [System.UnauthorizedAccessException] {
            $Attempt++
            if ($Attempt -ge 40) {
                Remove-Item -LiteralPath $TempPath -Force -ErrorAction SilentlyContinue
                throw
            }
            Start-Sleep -Milliseconds 25
        }
    }
    return $Clean
}

function Repair-HashiRemoteFirewallRules {
    param(
        [int]$EffectivePort,
        [string]$InstanceId,
        [string]$Policy = "",
        [string[]]$PairedAddress = @()
    )

    $PolicyName = ([string]$Policy).Trim().ToLower()
    if (-not $PolicyName) { $PolicyName = Get-RemoteDeclaredFirewallPolicy -HashiRoot $HashiRoot }
    if ($PolicyName -eq "manual") {
        # The operator owns the rules; nothing is read, created or narrowed.
        return [PSCustomObject]@{
            repaired = $false
            elevated = $true
            uac_declined = $false
            changes = @()
            error = ""
            health_accepted = $false
            policy = $PolicyName
            skipped = "policy_manual"
            remote_address = $null
        }
    }
    Assert-RemoteScopedProfiles -Profiles @("Domain", "Private") -Policy $PolicyName
    $TcpRemote = @()
    if ($PolicyName -eq "strict_paired") {
        # Paired peers only; an empty list must never fall back to the subnet.
        $TcpRemote = @($PairedAddress | ForEach-Object { ([string]$_).Trim() -split ',' } | ForEach-Object { ([string]$_).Trim() } | Where-Object { $_ -ne "" })
    } else {
        $TcpRemote = @("LocalSubnet")
    }

    $Names = Get-RemoteFirewallRuleNames -InstanceId $InstanceId -EffectivePort $EffectivePort
    $Changes = @()
    $ErrorList = @()
    if ($PolicyName -eq "strict_paired" -and $TcpRemote.Count -eq 0) {
        # Nothing is paired: fail closed. An existing rule is disabled rather
        # than left open to the whole subnet.
        $Existing = Get-NetFirewallRule -PolicyStore ActiveStore -Name $Names.Tcp -ErrorAction SilentlyContinue
        if ($Existing) {
            try {
                Set-NetFirewallRule -PolicyStore ActiveStore -Name $Names.Tcp -Enabled False -ErrorAction Stop
                $Changes += "tcp_rule_disabled_no_paired_peer"
            } catch {
                $ErrorList += "disable:$($_.Exception.Message)"
            }
        }
        # A port move leaves the previous rule behind; fail closed on every
        # rule this instance owns, not just the one for the current port.
        foreach ($StaleRule in (Get-StaleRemoteTcpRuleNames -InstanceId $InstanceId -CurrentName $Names.Tcp)) {
            try {
                Set-NetFirewallRule -PolicyStore ActiveStore -Name $StaleRule -Enabled False -ErrorAction Stop
                $Changes += "tcp_rule_stale_disabled:$StaleRule"
            } catch {
                $ErrorList += "stale-disable:$($_.Exception.Message)"
            }
        }
        return [PSCustomObject]@{
            repaired = ($ErrorList.Count -eq 0)
            elevated = $true
            uac_declined = $false
            changes = @($Changes)
            error = ($ErrorList -join "; ")
            health_accepted = $false
            policy = $PolicyName
            skipped = "no_paired_peer"
            remote_address = @()
        }
    }
    try {
        $Tcp = Get-NetFirewallRule -PolicyStore ActiveStore -Name $Names.Tcp -ErrorAction SilentlyContinue
        $TcpAnnotation = Get-RemoteFirewallRuleAnnotation -Purpose "tcp" -InstanceId $InstanceId -EffectivePort $EffectivePort
        if ($Tcp) {
            Set-NetFirewallRule -Name $Names.Tcp -Direction Inbound -Action Allow -Enabled $true `
                -Profile @("Domain", "Private") -Description $TcpAnnotation -ErrorAction Stop | Out-Null
            $TcpRule = Get-NetFirewallRule -PolicyStore ActiveStore -Name $Names.Tcp -ErrorAction Stop
            Set-NetFirewallPortFilter -AssociatedNetFirewallRule $TcpRule -Protocol TCP -LocalPort $EffectivePort -ErrorAction Stop
            Set-NetFirewallRule -PolicyStore ActiveStore -Name $Names.Tcp -Profile @("Domain", "Private") -ErrorAction Stop
            Set-NetFirewallAddressFilter -AssociatedNetFirewallRule $TcpRule -RemoteAddress $TcpRemote -ErrorAction Stop
            $Changes += "tcp_rule_updated"
        } else {
            New-NetFirewallRule -Name $Names.Tcp -DisplayName "HASHI Remote MSI TCP $EffectivePort" `
                -Description $TcpAnnotation -Direction Inbound -Action Allow -Protocol TCP `
                -LocalPort $EffectivePort -RemoteAddress $TcpRemote -Profile @("Domain", "Private") `
                -Enabled $true -ErrorAction Stop | Out-Null
            $Changes += "tcp_rule_created"
        }
        $Mdns = Get-NetFirewallRule -PolicyStore ActiveStore -Name $Names.Mdns -ErrorAction SilentlyContinue
        if (-not $Mdns) {
            $MdnsAnnotation = Get-RemoteFirewallRuleAnnotation -Purpose "mdns" -InstanceId $InstanceId -EffectivePort $EffectivePort
            New-NetFirewallRule -Name $Names.Mdns -DisplayName "HASHI Remote mDNS UDP 5353" `
                -Description $MdnsAnnotation -Direction Inbound -Action Allow -Protocol UDP `
                -LocalPort 5353 -RemoteAddress LocalSubnet -Profile @("Domain", "Private") `
                -Enabled $true -ErrorAction Stop | Out-Null
            $Changes += "mdns_rule_created"
        } else {
            # Host-shared rule: register this instance in its refcount annotation.
            $Instances = @($InstanceId)
            $Description = [string]$Mdns.Description
            if ($Description) {
                try {
                    $Parsed = $Description | ConvertFrom-Json
                    if ($Parsed.instances) { $Instances = @($Parsed.instances) + @($InstanceId) }
                } catch { }
            }
            $MdnsAnnotation = Get-RemoteFirewallRuleAnnotation -Purpose "mdns" -InstanceId $InstanceId `
                -EffectivePort $EffectivePort -ExtraInstances @($Instances)
            Set-NetFirewallRule -Name $Names.Mdns -Direction Inbound -Action Allow -Enabled $true `
                -Profile @("Domain", "Private") -Description $MdnsAnnotation -ErrorAction Stop | Out-Null
            $MdnsRule = Get-NetFirewallRule -PolicyStore ActiveStore -Name $Names.Mdns -ErrorAction Stop
            Set-NetFirewallPortFilter -AssociatedNetFirewallRule $MdnsRule -Protocol UDP -LocalPort 5353 -ErrorAction Stop
            Set-NetFirewallAddressFilter -AssociatedNetFirewallRule $MdnsRule -RemoteAddress LocalSubnet -ErrorAction Stop
            $Changes += "mdns_rule_registered"
        }
        # The new-port rule is live; retire this instance's rules for the
        # ports it no longer listens on so an old LocalSubnet allowance cannot
        # linger after a move.
        $StaleFailures = 0
        foreach ($StaleRule in (Get-StaleRemoteTcpRuleNames -InstanceId $InstanceId -CurrentName $Names.Tcp)) {
            try {
                Remove-NetFirewallRule -PolicyStore ActiveStore -Name $StaleRule -ErrorAction Stop
                $Changes += "tcp_rule_stale_removed:$StaleRule"
            } catch {
                $StaleFailures++
                $ErrorList += "stale-remove:$($_.Exception.Message)"
            }
        }
        $repaired = ($StaleFailures -eq 0)
    } catch {
        $repaired = $false
        $ErrorList += $_.Exception.Message
    }
    return [PSCustomObject]@{
        repaired = $repaired
        elevated = $true
        uac_declined = $false
        changes = @($Changes)
        error = ($ErrorList -join "; ")
        health_accepted = $false
        policy = $PolicyName
        skipped = ""
        remote_address = @($TcpRemote)
    }
}

function Invoke-RemoteFirewallRepair {
    param(
        [int]$EffectivePort,
        [string]$InstanceId,
        [string]$Policy = "",
        [string[]]$PairedAddress = @()
    )

    $IsElevated = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
    # Contract-test seam only: forces the single bounded UAC relaunch path so
    # automation never triggers a real elevation prompt.
    if ($env:HASHI_REMOTE_REPAIR_TEST_NON_ELEVATED -eq "1") { $IsElevated = $false }
    if ($IsElevated) {
        return Repair-HashiRemoteFirewallRules -EffectivePort $EffectivePort -InstanceId $InstanceId -Policy $Policy -PairedAddress $PairedAddress
    }

    # One bounded UAC elevation. The elevated child performs the repair and
    # emits its JSON diagnostics to the redirected file; refusing UAC is a
    # diagnostic outcome, never a loop or a retry storm.
    $ResultPath = Join-Path $env:TEMP ("hashi-remote-repair-{0}-{1}.json" -f $InstanceId, $PID)
    Remove-Item -LiteralPath $ResultPath -Force -ErrorAction SilentlyContinue
    $PairedArguments = @()
    if ($PairedAddress) {
        # One parameter occurrence only: repeating -PairedAddress makes PowerShell
        # refuse the whole command line, so several peers travel as one comma list.
        $JoinedAddresses = (@($PairedAddress | Where-Object { ([string]$_).Trim() -ne "" } | ForEach-Object { ([string]$_).Trim() }) -join ",")
        if ($JoinedAddresses) { $PairedArguments = @("-PairedAddress", $JoinedAddresses) }
    }
    $ChildArgs = @(
        "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-File", "`"$PSCommandPath`"",
        "doctor", "-Repair", "-OutputFormat", "Json",
        "-Policy", $Policy,
        "-HashiRoot", "`"$HashiRoot`"",
        $PairedArguments
        "-CodeRoot", "`"$CodeRoot`"",
        "-Python", "`"$Python`"",
        "-Port", "$EffectivePort"
    )
    try {
        $Child = Start-Process -FilePath "powershell.exe" -ArgumentList $ChildArgs `
            -Verb RunAs -Wait -PassThru -RedirectStandardOutput $ResultPath
        $ChildExit = [int]$Child.ExitCode
        $ChildOutput = ""
        if (Test-Path -LiteralPath $ResultPath) {
            $ChildOutput = Get-Content -LiteralPath $ResultPath -Raw
        }
        $ChildRepair = $null
        if ($ChildOutput) {
            try {
                $Parsed = $ChildOutput | ConvertFrom-Json
                if ($Parsed -and $Parsed.repair) { $ChildRepair = $Parsed.repair }
            } catch { }
        }
        if ($null -ne $ChildRepair) {
            return [PSCustomObject]@{
                repaired = [bool]$ChildRepair.repaired
                elevated = $true
                uac_declined = $false
                changes = @([string[]]$ChildRepair.changes)
                error = [string]$ChildRepair.error
                health_accepted = [bool]$ChildRepair.health_accepted
                child_exit = $ChildExit
            }
        }
        return [PSCustomObject]@{
            repaired = ($ChildExit -eq 0)
            elevated = $true
            uac_declined = $false
            changes = @()
            error = if ($ChildExit -ne 0) { "elevated repair exited with code $ChildExit" } else { "" }
            health_accepted = $false
            child_exit = $ChildExit
        }
    } catch {
        $Message = $_.Exception.Message
        $Declined = $Message -match "(?i)canceled|cancelled|denied|refused|declined"
        return [PSCustomObject]@{
            repaired = $false
            elevated = $false
            uac_declined = $Declined
            changes = @()
            error = $Message
            health_accepted = $false
            child_exit = $null
        }
    }
}

function Show-RemoteDoctor {
    param([bool]$MachineJson = $false, $RepairOutcome = $null)

    $EffectivePort = Get-RemotePort
    $UseTls = Get-RemoteUseTls
    $InstanceId = [string]$SupervisorIdentity.instance_id

    $WslStatus = $null
    $WslError = $null
    $WslCommand = Get-Command wsl.exe -ErrorAction SilentlyContinue
    $WslAvailable = $null -ne $WslCommand
    if ($WslAvailable) {
        try {
            $WslStatus = (& $WslCommand.Source --status 2>$null) -join "`n"
        } catch {
            $WslAvailable = $false
            $WslError = $_.Exception.Message
        }
    }

    $Probe = Get-RemoteHealthProbe -EffectivePort $EffectivePort
    $Health = $Probe.Health
    $HealthError = $Probe.Error
    $Acceptance = Get-RemoteHealthAcceptance -Probe $Probe
    $Discovery = if ($null -ne $Health) { $Health.discovery } else { $null }
    $Backends = @()
    if ($null -ne $Discovery) { $Backends = @($Discovery.backends) }
    $Advertising = if ($Backends.Count -gt 0) {
        @($Backends | Where-Object { $_.advertising -ne $true }).Count -eq 0
    } else { $false }
    $Browsing = if ($Backends.Count -gt 0) {
        @($Backends | Where-Object { $_.browsing -ne $true }).Count -eq 0
    } else { $false }

    $Listener = Get-RemoteListenerDiagnostics -EffectivePort $EffectivePort -HealthReachable ($null -ne $Health)
    $ListenerPath = if (@($Listener.listeners).Count -gt 0) { [string]$Listener.listeners[0].executable_path } else { "" }
    $Firewall = Get-RemoteFirewallDiagnostics -EffectivePort $EffectivePort -InstanceId $InstanceId -ListenerProcessPath $ListenerPath
    $Mdns = Get-RemoteMdnsDiagnostics -Health $Health -FirewallDiagnostics $Firewall

    # ── v1 lan_readiness snapshot ───────────────────────────────────
    $ObservedAt = [int][DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    $ReasonCodes = @()
    if ($Listener.reason_code) { $ReasonCodes += $Listener.reason_code }
    if ($Firewall.reason_code) { $ReasonCodes += $Firewall.reason_code }
    if ($Mdns.advertising -eq "degraded") { $ReasonCodes += "mdns_advertise_failed" }
    if ($Mdns.browsing -eq "degraded") { $ReasonCodes += "mdns_browse_failed" }
    if ($Mdns.rule_issues.Count -gt 0) { $ReasonCodes += "mdns_rule_missing" }
    if ($null -eq $Health) { $ReasonCodes += "remote_process_down" }
    $ReasonCodes += "mdns_visibility_unverified"
    $ReasonCodes += "lan_reachability_unverified"

    $Snapshot = [ordered]@{
        schema_version = 1
        instance_id = $InstanceId
        state = "unknown"
        observed_at = $ObservedAt
        source = "windows_doctor"
        process = [ordered]@{
            state = if ($null -ne $Health) { "ok" } else { "degraded" }
        }
        listener = [ordered]@{
            state = $Listener.state
            address = if (@($Listener.listeners).Count -gt 0) { [string]$Listener.listeners[0].address } else { $null }
            port = $EffectivePort
            pid = if (@($Listener.listeners).Count -gt 0) { [int]$Listener.listeners[0].pid } else { $null }
        }
        firewall = [ordered]@{
            state = $Firewall.state
            reason_code = $Firewall.reason_code
            effective_policy_checked = [bool]$Firewall.effective_policy_checked
        }
        mdns = [ordered]@{
            advertising = $Mdns.advertising
            browsing = $Mdns.browsing
            external_visibility = "unknown"
        }
        external_reachability = [ordered]@{
            state = "unknown"
            reason_code = "lan_reachability_unverified"
        }
        reason_codes = @($ReasonCodes | Select-Object -Unique)
    }
    if ($Snapshot.listener.state -eq "ok" -and $null -ne $Health -and $Snapshot.firewall.state -in @("ok", "unknown")) {
        $Snapshot.state = "ok"
    } else {
        $Snapshot.state = "degraded"
    }

    $Push = Push-RemoteLanReadinessReport -Snapshot $Snapshot -EffectivePort $EffectivePort -UseTls $UseTls

    if ($null -ne $RepairOutcome) {
        $RepairOutcome.health_accepted = [bool]$Acceptance.Accepted
    }

    $LegacyFirewallRules = @($Firewall.legacy_rule_matches)

    $Human = [PSCustomObject]@{
        HashiRoot = $HashiRoot
        RemotePort = $EffectivePort
        Listening = @($Listener.listeners).Count -gt 0
        ListenerAddresses = @($Listener.listeners | ForEach-Object { $_.address })
        ListenerPids = @($Listener.listeners | ForEach-Object { $_.pid })
        OwnedTcpRule = $Firewall.tcp_rule.name
        OwnedTcpRulePresent = [bool]$Firewall.tcp_rule.present
        OwnedTcpRuleIssues = @($Firewall.tcp_rule_issues)
        FirewallState = $Firewall.state
        FirewallReasonCode = $Firewall.reason_code
        EffectivePolicyChecked = [bool]$Firewall.effective_policy_checked
        ExplicitBlockEvidence = @($Firewall.explicit_block_evidence | ForEach-Object { $_.display_name })
        LocalRulesIgnoredByPolicy = [bool]$Firewall.local_rules_ignored_by_policy
        OwnedMdnsRule = $Firewall.mdns_rule.name
        OwnedMdnsRulePresent = [bool]$Firewall.mdns_rule.present
        OwnedMdnsRuleIssues = @($Firewall.mdns_rule_issues)
        FirewallRuleCount = @($LegacyFirewallRules).Count
        FirewallRules = @($LegacyFirewallRules)
        WslAvailable = $WslAvailable
        WslStatus = $WslStatus
        WslError = $WslError
        RemoteReachable = $null -ne $Health
        RemoteHealthUri = $Probe.Uri
        RemoteHealthState = if ($null -ne $Health) { $Health.status } else { "unreachable" }
        RemoteHealthMode = $Acceptance.Mode
        RemoteAccepted = [bool]$Acceptance.Accepted
        AcceptanceReason = $Acceptance.Reason
        DiscoveryState = if ($null -ne $Discovery) { $Discovery.state } else { "unavailable" }
        DiscoveryReadiness = if ($null -ne $Discovery) { $Discovery.readiness } else { "unavailable" }
        Advertising = $Advertising
        Browsing = $Browsing
        PeerCount = if ($null -ne $Discovery) { $Discovery.peer_count } else { 0 }
        TrustState = if ($null -ne $Discovery) { $Discovery.trust_state } else { "unknown" }
        TrustedPeerCount = if ($null -ne $Discovery) { $Discovery.trusted_peer_count } else { 0 }
        StaticSeedFallbackActive = if ($null -ne $Discovery) { $Discovery.static_seed_fallback_active } else { $false }
        DiscoveryErrors = @($Backends | Where-Object { $_.last_error } | ForEach-Object { "$($_.backend): $($_.last_error)" })
        LanReadinessState = $Snapshot.state
        LanReadinessReasonCodes = @($Snapshot.reason_codes)
        SnapshotPushed = [bool]$Push.pushed
        HealthError = $HealthError
        Command = $CommandPreview
    }

    if ($MachineJson) {
        $Machine = [ordered]@{
            schema_version = 1
            timestamp = (Get-Date).ToString("o")
            instance_id = $InstanceId
            remote_port = $EffectivePort
            hashi_root = $HashiRoot
            code_root = $CodeRoot
            firewall = $Firewall
            listener = $Listener
            mdns = $Mdns
            local_health = [ordered]@{
                reachable = $null -ne $Health
                uri = $Probe.Uri
                state = if ($null -ne $Health) { $Health.status } else { "unreachable" }
                mode = $Acceptance.Mode
                accepted = [bool]$Acceptance.Accepted
                reason = $Acceptance.Reason
                error = $HealthError
            }
            wsl = [ordered]@{ available = $WslAvailable; status = $WslStatus; error = $WslError }
            lan_readiness = $Snapshot
            push = $Push
            repair = if ($null -ne $RepairOutcome) { $RepairOutcome } else { $null }
            command = $CommandPreview
        }
        [Console]::Out.WriteLine(($Machine | ConvertTo-Json -Depth 10))
        if (-not $Push.pushed -and $Push.error) {
            [Console]::Error.WriteLine("lan_readiness report was not pushed to the Remote: $($Push.error)")
        } elseif ($Push.pushed -and -not $Push.ok) {
            [Console]::Error.WriteLine("lan_readiness report was rejected by the Remote")
        }
        if (-not $Acceptance.Accepted) {
            exit 2
        }
        return
    }

    $Human | Format-List
    if (-not $Acceptance.Accepted) {
        exit 2
    }
}

# A same-named task can belong to a different home after an installation move.
# Refuse to overwrite or control it until its ownership is reconciled.
if ($Action -in @("register", "install", "enable", "disable", "unregister", "uninstall", "start", "stop", "restart")) {
    $ExistingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -ne $ExistingTask) {
        $ExistingRoot = [string](@($ExistingTask.Actions)[0].WorkingDirectory)
        if ([string]::IsNullOrWhiteSpace($ExistingRoot) -or -not
            ([System.IO.Path]::GetFullPath($ExistingRoot)).TrimEnd('\').Equals(
                $HashiRoot.TrimEnd('\'), [StringComparison]::OrdinalIgnoreCase
            )) {
            throw "Refusing Remote task '$TaskName': its working directory does not match this instance home."
        }
    }
}

switch ($Action) {
    { $_ -in "register", "install", "enable" } {
        $LegacyTask = $ExistingTask
        $Previous = Get-RemoteServiceDefinition
        $Activate = $Action -eq "enable" -or $null -ne $LegacyTask -or $Previous.WasRunning
        Register-HashiRemoteSupervisor -Previous $Previous -LegacyTask $LegacyTask -Activate:$Activate
        if (-not $Activate) { break }

        $StartRequested = $false
        $Retired = $false
        try {
            if ($null -ne $LegacyTask) {
                # Keep its registration and credentials until the new service
                # has proved it can serve the same instance.
                Stop-ScheduledTask -TaskName $TaskName -ErrorAction Stop
                if (-not (Stop-OwnedRemoteProcesses)) {
                    throw "The logon-triggered Remote supervisor did not stop, so the service cannot take the port"
                }
            }
            $StartRequested = $true
            Start-RemoteSupervisor
            Wait-RemoteHealthAcceptance -EffectivePort (Get-RemotePort) | Out-Null
            Set-RemoteServiceStartMode -Mode auto
            if ($null -ne $LegacyTask) { $Retired = Remove-RemoteLegacyTask }
        } catch {
            $Failure = $_.Exception.Message
            if ($Previous.WasRunning) {
                $Rollback = Restore-RemoteServiceAfterFailure -Previous $Previous
                throw "Remote service '$ServiceName' failed acceptance: $Failure.$Rollback"
            }
            # A refused switch must not leave Remote down: stop the new
            # definition, keep it from booting, and start the old supervisor.
            try { Set-RemoteServiceStartMode -Mode manual } catch {
                $Failure += ". Could not set Manual startup: $($_.Exception.Message)"
            }
            if ($StartRequested) {
                try { Stop-RemoteSupervisor } catch {
                    throw "Remote service '$ServiceName' failed acceptance: $Failure. Could not stop the new service: $($_.Exception.Message)"
                }
            }
            if ($null -ne $LegacyTask) {
                try { Start-ScheduledTask -TaskName $TaskName -ErrorAction Stop } catch {
                    throw "Remote service '$ServiceName' failed acceptance: $Failure. Could not restart the logon-triggered task: $($_.Exception.Message)"
                }
                # A restarted task is not a recovered supervisor: only its own
                # /health receipt shows that Remote is reachable again.
                $Restored = $null
                $RestoreError = $null
                try {
                    $Restored = Wait-RemoteHealthAcceptance -EffectivePort (Get-RemotePort)
                } catch {
                    $RestoreError = $_.Exception.Message
                }
                if ($null -ne $Restored) {
                    throw "Remote service '$ServiceName' failed acceptance: $Failure. The logon-triggered task was restarted and answered /health ($($Restored.Mode))."
                }
                throw "Remote service '$ServiceName' failed acceptance: $Failure. The logon-triggered task was restarted but did not answer /health: $RestoreError"
            }
            throw "Remote service '$ServiceName' failed acceptance: $Failure"
        }
        if ($Retired) {
            # The retired task's principal no longer needs the credential: drop the
            # grant the switch kept for it, leaving this instance's service SID as
            # the only runtime reader.
            try {
                Protect-RemoteCredentialAccess `
                    -Principal (Get-RemoteRuntimePrincipal -ResolvedPrincipal $null) `
                    -WithdrawSid @(Get-RemoteTaskPrincipalSid $LegacyTask)
            } catch {
                Write-Host "Could not withdraw the previous supervisor's credential grant: $($_.Exception.Message)"
            }
            Write-Host "Removed logon-triggered Remote task '$TaskName' after the service passed acceptance"
        }
        Write-Host "Activated Remote service '$ServiceName'"
    }
    "disable" {
        Stop-RemoteSupervisor
        if ($null -ne (Get-RemoteService)) {
            Set-Service -Name $ServiceName -StartupType Disabled
        }
        if ($null -ne (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue)) {
            Disable-ScheduledTask -TaskName $TaskName | Out-Null
        }
        Write-Host "Disabled Remote service '$ServiceName'"
    }
    { $_ -in "unregister", "uninstall" } {
        Stop-RemoteSupervisor
        if ($null -ne (Get-RemoteService)) {
            & sc.exe delete $ServiceName | Out-Null
        }
        Remove-RemoteLegacyTask | Out-Null
        if (Test-Path -LiteralPath $RestartController -PathType Leaf) {
            & $RestartController unregister `
                -HashiRoot $HashiRoot `
                -CodeRoot $CodeRoot `
                -Python $Python `
                -InstanceId $SupervisorIdentity.instance_id
        }
        Write-Host "Unregistered Remote service '$ServiceName'"
    }
    "start" {
        $ResolvedPrincipal = Resolve-RemoteTaskPrincipal
        Protect-RemoteCredentialAccess -Principal (Get-RemoteRuntimePrincipal -ResolvedPrincipal $ResolvedPrincipal)
        & $RestartController ensure -HashiRoot $HashiRoot -CodeRoot $CodeRoot `
            -Python $Python -TaskUserId $ResolvedPrincipal.UserId -TriggerUserId (Get-RemoteTriggerSid) `
            -InstanceId $SupervisorIdentity.instance_id
        Start-RemoteSupervisor
        Wait-RemoteHealthAcceptance -EffectivePort (Get-RemotePort) | Out-Null
    }
    "stop" {
        Stop-RemoteSupervisor
    }
    "restart" {
        $ResolvedPrincipal = Resolve-RemoteTaskPrincipal
        Protect-RemoteCredentialAccess -Principal (Get-RemoteRuntimePrincipal -ResolvedPrincipal $ResolvedPrincipal)
        & $RestartController ensure -HashiRoot $HashiRoot -CodeRoot $CodeRoot `
            -Python $Python -TaskUserId $ResolvedPrincipal.UserId -TriggerUserId (Get-RemoteTriggerSid) `
            -InstanceId $SupervisorIdentity.instance_id
        Stop-RemoteSupervisor
        Start-RemoteSupervisor
        Wait-RemoteHealthAcceptance -EffectivePort (Get-RemotePort) | Out-Null
    }
    "status" {
        $Service = Get-RemoteService
        if ($null -ne $Service) {
            [PSCustomObject]@{
                InstanceId = $SupervisorIdentity.instance_id
                ServiceName = $Service.Name
                State = [string]$Service.Status
                StartType = [string]$Service.StartType
                DisplayName = $Service.DisplayName
                Command = $CommandPreview
            } | Format-List
            return
        }
        $Task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($null -eq $Task) {
            Write-Host "Remote service '$ServiceName' is not registered"
            exit 2
        }
        $Info = Get-ScheduledTaskInfo -TaskName $TaskName
        [PSCustomObject]@{
            InstanceId = $SupervisorIdentity.instance_id
            TaskName = $Task.TaskName
            State = $Task.State
            LastRunTime = $Info.LastRunTime
            LastTaskResult = $Info.LastTaskResult
            NextRunTime = $Info.NextRunTime
            UserId = $Task.Principal.UserId
            Command = $CommandPreview
        } | Format-List
    }
    "logs" {
        if (Test-Path $LogPath) {
            Get-Content -Path $LogPath -Tail 120
        } else {
            Write-Host "No supervisor log found at $LogPath"
        }
    }
    "command" {
        [PSCustomObject]@{
            InstanceId = $SupervisorIdentity.instance_id
            TaskName = $TaskName
            Command = $CommandPreview
        } | Format-List
    }
    "firewall-policy" {
        $Stored = Set-RemoteDeclaredFirewallPolicy -HashiRoot $HashiRoot -Policy $Policy
        if ($OutputFormat -eq "Json" -or $Json) {
            [PSCustomObject]@{ ok = $true; policy = $Stored } | ConvertTo-Json -Compress
        } else {
            "Firewall policy set to: $Stored"
        }
    }
    "doctor" {
        $RepairOutcome = $null
        if ($Repair) {
            $RepairOutcome = Invoke-RemoteFirewallRepair `
                -EffectivePort (Get-RemotePort) `
                -InstanceId ([string]$SupervisorIdentity.instance_id) `
                -Policy $Policy `
                -PairedAddress $PairedAddress
        }
        $MachineJson = ($Json -or $OutputFormat -eq "Json")
        Show-RemoteDoctor -MachineJson $MachineJson -RepairOutcome $RepairOutcome
        if ($Repair -and $null -ne $RepairOutcome) {
            if ($RepairOutcome.repaired -and $RepairOutcome.health_accepted) {
                exit 0
            }
            if ($RepairOutcome.repaired) {
                exit 2
            }
            exit 4
        }
    }
}
