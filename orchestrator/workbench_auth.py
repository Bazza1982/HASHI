"""Private instance credentials prepared during personal Functions startup."""
from __future__ import annotations

import logging
import os
import re
import secrets
import subprocess
import time
from collections.abc import Iterable
from pathlib import Path

from orchestrator.config_json import ConfigDocument, write_config_json


# Persisted after an explicit /remote token clear so startup provisioning does
# not recreate a credential the owner deliberately removed.
REMOTE_SHARED_TOKEN_DISABLED_KEY = "hashi_remote_shared_token_disabled"

_WINDOWS_SID = re.compile(r"S-1(?:-\d+)+", re.IGNORECASE)
_WINDOWS_REMOTE_QUERY_TIMEOUT = 30
_WINDOWS_QUERY_PHASE = re.compile(r"HASHI_REMOTE_QUERY_PHASE:([a-z_]{1,40}):(\d{1,12})")


def _windows_query_phase(stderr: str | bytes | None) -> tuple[str, int]:
    text = stderr.decode("utf-8", errors="replace") if isinstance(stderr, bytes) else (stderr or "")
    phase, elapsed_ms = "powershell_startup", 0
    for line in text.splitlines():
        match = _WINDOWS_QUERY_PHASE.fullmatch(line.strip())
        if match:
            phase, elapsed_ms = match.group(1), int(match.group(2))
    return phase, elapsed_ms


def _windows_remote_runtime_sids(
    root: Path, instance_id: str | None = None
) -> tuple[str, ...]:
    """Resolve the exact registered Remote task without machine-wide enumeration."""

    if os.name != "nt":
        return ()
    from remote.supervisor_identity import resolve_supervisor_identity

    # Callers publishing a document that is not on disk yet (first
    # agents.json) name the instance they are publishing for.
    identity = (
        resolve_supervisor_identity(root)
        if instance_id is None
        else resolve_supervisor_identity(root, instance_id=instance_id)
    )
    task_name = identity.windows_task_name
    powershell = (
        Path(os.environ.get("SystemRoot", r"C:\Windows"))
        / "System32"
        / "WindowsPowerShell"
        / "v1.0"
        / "powershell.exe"
    )
    script = r"""
$ErrorActionPreference = 'Stop'
$queryClock = [System.Diagnostics.Stopwatch]::StartNew()
function Write-QueryPhase([string]$Phase) {
    [Console]::Error.WriteLine(
        'HASHI_REMOTE_QUERY_PHASE:' + $Phase + ':' + $queryClock.ElapsedMilliseconds
    )
}
Write-QueryPhase 'script_ready'
# The installer registers one instance task in the scheduler root. Accessing
# that exact task through COM avoids loading ScheduledTasks/CIM and enumerating
# every task during cold startup.
$service = New-Object -ComObject 'Schedule.Service'
Write-QueryPhase 'service_created'
$service.Connect()
Write-QueryPhase 'connected'
$folder = $service.GetFolder('\')
Write-QueryPhase 'folder_opened'
try {
    $task = $folder.GetTask($env:HASHI_REMOTE_PRINCIPAL_QUERY_TASK)
} catch {
    $failure = $_.Exception
    while ($failure.InnerException) { $failure = $failure.InnerException }
    # Only ERROR_FILE_NOT_FOUND means the exact task is not installed. Access,
    # scheduler, and other failures must abort before publishing credentials.
    if ($failure.HResult -ne -2147024894) { throw }
    Write-QueryPhase 'task_missing'
    [Console]::Out.WriteLine('ABSENT')
    exit 0
}
Write-QueryPhase 'task_found'
if ($task.Path -ne ('\' + $env:HASHI_REMOTE_PRINCIPAL_QUERY_TASK)) {
    throw 'Remote task registration path does not match this instance'
}
$principal = [string]$task.Definition.Principal.UserId
if ([string]::IsNullOrWhiteSpace($principal)) {
    throw 'Remote task has no principal'
}
Write-QueryPhase 'principal_read'
try {
    $sid = [System.Security.Principal.SecurityIdentifier]::new($principal).Value
} catch {
    $account = [System.Security.Principal.NTAccount]::new($principal)
    $sid = [string]$account.Translate(
        [System.Security.Principal.SecurityIdentifier]
    ).Value
}
Write-QueryPhase 'sid_resolved'
[Console]::Out.WriteLine("SID:$sid")
"""
    environment = dict(os.environ)
    environment["HASHI_REMOTE_PRINCIPAL_QUERY_TASK"] = task_name
    started = time.monotonic()
    try:
        result = subprocess.run(
            [
                str(powershell),
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                script,
            ],
            capture_output=True,
            text=True,
            timeout=_WINDOWS_REMOTE_QUERY_TIMEOUT,
            env=environment,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired as error:
        phase, elapsed_ms = _windows_query_phase(error.stderr)
        raise RuntimeError(
            "Timed out resolving the registered Remote runtime principal "
            f"({_WINDOWS_REMOTE_QUERY_TIMEOUT} seconds; stage={phase}, "
            f"script_elapsed_ms={elapsed_ms})"
        ) from error
    elapsed = time.monotonic() - started
    if result.returncode == 0 and elapsed >= 10:
        _phase, script_elapsed_ms = _windows_query_phase(result.stderr)
        script_elapsed = script_elapsed_ms / 1000
        logging.getLogger(__name__).warning(
            "Windows Remote principal query took %.3fs "
            "(PowerShell startup/exit %.3fs, scheduler query %.3fs)",
            elapsed, max(0, elapsed - script_elapsed), script_elapsed,
        )
    output = result.stdout.strip()
    if result.returncode != 0:
        details = (result.stderr or result.stdout or "").strip().splitlines()
        suffix = f": {details[-1][:500]}" if details else ""
        raise RuntimeError(
            "Could not resolve the registered Remote runtime principal "
            f"(exit {result.returncode}){suffix}"
        )
    if output == "ABSENT":
        return ()
    sid = output.removeprefix("SID:").strip()
    if not _WINDOWS_SID.fullmatch(sid):
        raise RuntimeError("Registered Remote runtime principal returned an invalid SID")
    return (sid.upper(),)


def resolve_remote_runtime_sids(
    root: Path, *, instance_id: str | None = None
) -> tuple[str, ...]:
    """Return the registered Remote consumers for private config publication.

    Credential writers must carry these principals onto atomic candidates;
    otherwise a writer running under a different account can strand Remote.
    ``instance_id`` lets a publisher that is creating the root declaration name
    the instance whose ``HashiRemote-<slug>`` task to query, instead of relying
    on an agents.json that does not exist yet.
    Resolution failures deliberately propagate before publication.
    """
    if os.name == "nt":
        # A deliberately disabled connector has no runtime principal to serve.
        # Reuse the authoritative lifecycle configuration and avoid making an
        # unrelated Task Scheduler query part of Core/Functions readiness.
        from orchestrator.remote_lifecycle import load_settings

        if not load_settings(root).enabled:
            return ()
    if instance_id:
        # The caller-supplied identity is only the authority while the
        # declaration is not on disk yet; an existing agents.json wins.
        from remote.supervisor_identity import resolve_supervisor_identity

        if resolve_supervisor_identity(root).source != "agents_json":
            return _windows_remote_runtime_sids(root, instance_id)
    return _windows_remote_runtime_sids(root)


def ensure_local_api_credential(
    document: ConfigDocument,
    *,
    profile: str,
    instance_root: Path | str,
    instance_id: str | None = None,
    remote_runtime_sids: Iterable[str] | None = None,
) -> ConfigDocument:
    """Prepare missing personal instance keys without replacing existing secrets.

    The local API and authenticated Remote lifecycle hop are installed together.
    Publish both keys privately in one revision-checked transaction so a normal
    installation never needs a separate feature-enablement step. Enterprise
    credentials remain owned by the configured authentication provider.

    ``instance_root`` names the instance these credentials serve. It is
    required because the document's own directory is not authoritative: the
    legacy layout keeps ``secrets.json`` outside the instance directory, and
    resolving Remote from there leaves the running account without read access.
    """
    if profile != "personal":
        return document
    current = document.get("workbench_admin_token")
    if current is not None and not isinstance(current, str):
        raise ValueError("workbench_admin_token must be a string")
    network = document.get("hashi_remote_shared_token")
    if network is not None and not isinstance(network, str):
        raise ValueError("hashi_remote_shared_token must be a string")
    needs_network = not (
        (isinstance(network, str) and network.strip())
        or os.environ.get("HASHI_REMOTE_SHARED_TOKEN", "").strip()
        # An explicit clear must survive the next startup, otherwise the
        # auto-provisioning below would silently recreate the credential.
        or bool(document.get(REMOTE_SHARED_TOKEN_DISABLED_KEY))
    )
    needs_local = not (isinstance(current, str) and current.strip())
    if isinstance(remote_runtime_sids, (str, bytes)):
        raise TypeError("remote_runtime_sids must be an iterable of SIDs")
    runtime_sids = (
        tuple(remote_runtime_sids)
        if remote_runtime_sids is not None
        else resolve_remote_runtime_sids(
            Path(instance_root).expanduser().resolve(),
            instance_id=str(instance_id).strip() if instance_id else None,
        )
    )
    if not needs_local and not needs_network:
        if runtime_sids:
            from tools.private_files import protect_private_file

            protect_private_file(
                document.source,
                additional_full_control_sids=runtime_sids,
            )
        return document
    updated = document.copy()
    if needs_network:
        updated["hashi_remote_shared_token"] = secrets.token_urlsafe(48)
    if needs_local:
        updated["workbench_admin_token"] = secrets.token_urlsafe(48)
    updated.revision = write_config_json(
        updated.source,
        updated,
        private_full_control_sids=runtime_sids,
    )
    return updated


def issue_scheduler_tool_token(secret, *, instance_id, agent_id, request_id, audience, tools,
                               run_id=None, fencing_token=None, now=None):
    """Delegate Scheduler calls to one signed Run attempt, never API administration."""
    import base64
    import hashlib
    import hmac
    import json
    import time

    if not all(isinstance(value, str) and value.strip()
               for value in (secret, instance_id, agent_id, request_id, audience)):
        raise ValueError("Scheduler tool credential requires a complete Run identity")
    claims = {"purpose": "hashi-scheduler-tool-v1", "instance": instance_id,
              "agent": agent_id, "request": request_id, "audience": audience,
              "tools": sorted(set(tools)), "expires": int(time.time() if now is None else now) + 3600}
    if run_id is not None or fencing_token is not None:
        if not isinstance(run_id, str) or not run_id.strip() or type(fencing_token) is not int or fencing_token <= 0:
            raise ValueError("Scheduler tool credential requires a valid Run attempt")
        claims.update(run_id=run_id, fencing_token=fencing_token)
    body = base64.urlsafe_b64encode(json.dumps(claims, sort_keys=True, separators=(",", ":")).encode()).decode().rstrip("=")
    signature = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    return body + "." + signature


def scheduler_tool_token_claims(secret, token, *, instance_id, agent_id, audience, tool, now=None):
    """Return authenticated claims only; PAO must separately fence the live effect."""
    import base64
    import hashlib
    import hmac
    import json
    import time

    if not secret or not isinstance(token, str) or len(token) > 8192:
        return None
    try:
        body, signature = token.split(".")
        expected = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return None
        claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if not isinstance(claims, dict):
            return None
        current = time.time() if now is None else now
        valid = (
            claims.get("purpose") == "hashi-scheduler-tool-v1"
            and claims.get("instance") == instance_id
            and claims.get("agent") == agent_id
            and claims.get("audience") == audience
            and isinstance(claims.get("request"), str) and claims["request"]
            and isinstance(claims.get("tools"), list) and tool in claims["tools"]
            and type(claims.get("expires")) is int
            and current < claims["expires"] <= current + 3600
        )
        return claims if valid else None
    except (ValueError, TypeError, KeyError, UnicodeError):
        return None


def verify_scheduler_tool_token(secret, token, **bindings):
    """Compatibility predicate; destructive callers must also validate PAO liveness."""
    return scheduler_tool_token_claims(secret, token, **bindings) is not None
# HASHI-Fingerprint: hfp_639484c6271d473aa7a60c75fdeb69b3
