"""Readiness and bounded recovery for the selected /browser route."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import os
import re
import time

from orchestrator.process_execution import decode_process_output, resolve_argv_invocation


@dataclass(frozen=True)
class BrowserReadiness:
    ready: bool
    reason: str = ""
    recovery: str = ""
    browsers: tuple[dict, ...] = ()


def registered_extension_browsers(status, instance_id, *, now=None, topology=False):
    """Return only live registrations for this instance's extension transport."""
    expected = str(instance_id or "").strip().casefold()
    if not isinstance(status, dict) or not expected or str(status.get("instance_id") or "").strip().casefold() != expected:
        return ()
    now = time.time() if now is None else now
    browsers = []
    for row in status.get("capabilities") or ():
        if not isinstance(row, dict) or row.get("capability_kind") != "browser_control":
            continue
        if str(row.get("instance_id") or expected).casefold() != expected:
            continue
        if str(row.get("provider_id") or "extension").casefold() != "extension":
            continue
        try:
            live = topology if "expires_at" not in row else float(row["expires_at"]) > now
        except (TypeError, ValueError):
            continue
        if live:
            browsers.append(row)
    return tuple(browsers)


async def _probe_command(executable, *arguments):
    invocation = resolve_argv_invocation((executable, *arguments))
    process = await asyncio.create_subprocess_exec(
        *invocation.argv, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), 4)
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
    return process.returncode, decode_process_output(output)


async def _native_cli_ready(runtime):
    backend_id = getattr(runtime.config, "active_backend", "")
    backend = getattr(runtime.backend_manager, "current_backend", None)
    flag = {"codex-cli": "--search", "claude-cli": "--tools"}.get(backend_id)
    if not flag or not getattr(backend, "cmd_base", None):
        return False
    # The managed Codex invocation deliberately disables its native search.
    if backend_id == "codex-cli" and getattr(backend, "_hashi_mcp_enabled", False):
        return False
    auth = ("login", "status") if backend_id == "codex-cli" else ("auth", "status", "--json")
    (help_status, help_text), (auth_status, auth_text) = await asyncio.gather(
        _probe_command(backend.cmd_base, "--help"),
        _probe_command(backend.cmd_base, *auth),
    )
    if help_status != 0 or flag not in help_text or auth_status != 0:
        return False
    if backend_id == "claude-cli":
        status = json.loads(auth_text)
        return isinstance(status, dict) and status.get("loggedIn") is True
    return True


async def _warm_extension_worker(instance_id):
    """Start only one existing, unambiguous task installed for this instance."""
    if os.name != "nt" or not re.fullmatch(r"[A-Za-z0-9_-]+", instance_id):
        return "recovery_unavailable"
    prefix = f"HASHI-{instance_id}-DeviceControl-Browser"
    # The installer owns this name and sets IgnoreNew. Never change a task,
    # start a different instance, open a browser, or choose among profiles.
    script = (
        "$ErrorActionPreference='Stop';"
        "$tasks=@(Get-ScheduledTask -TaskName '" + prefix + "*' -ErrorAction SilentlyContinue | "
        "Where-Object { $_.TaskPath -eq [string][char]92 -and "
        "$_.Actions.Count -eq 1 -and $_.Actions[0].Arguments -match 'tools[.]device_control_worker' -and "
        "($_.TaskName -eq '" + prefix + "' -or $_.TaskName -like '" + prefix + "-*') });"
        "if ($tasks.Count -ne 1 -or $tasks[0].State -eq 'Disabled') { 'unavailable'; exit };"
        "if ($tasks[0].State -eq 'Running') { 'running'; exit };"
        "$tasks[0] | Start-ScheduledTask; 'started'"
    )
    code, output = await _probe_command(
        "powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script
    )
    if code:
        return "recovery_unavailable"
    return {"started": "worker_started", "running": "worker_running"}.get(
        output.strip(), "recovery_unavailable"
    )


async def _extension_readiness(runtime, *, recover):
    read = getattr(getattr(runtime, "orchestrator", None), "refresh_capability_status", None)
    instance = str(getattr(getattr(runtime, "global_config", None), "instance_id", "") or "")
    if not callable(read) or not instance:
        return BrowserReadiness(False, "registration_unavailable")

    async def ready_browsers():
        browsers = registered_extension_browsers(await asyncio.wait_for(read(), 2), instance)
        return tuple(row for row in browsers if "get_text" in (row.get("supported_actions") or ()))

    try:
        browsers = await ready_browsers()
    except (OSError, TimeoutError):
        if not recover:
            return BrowserReadiness(False, "registration_unavailable")
        browsers = ()
    if browsers or not recover:
        return BrowserReadiness(bool(browsers), "" if browsers else "registration_missing", browsers=browsers)
    try:
        attempted = await _warm_extension_worker(instance)
    except (OSError, TimeoutError):
        attempted = "recovery_unavailable"
    if attempted != "recovery_unavailable":
        try:
            async with asyncio.timeout(5):
                for _ in range(6):
                    await asyncio.sleep(0.5)
                    try:
                        browsers = await ready_browsers()
                    except (OSError, TimeoutError):
                        continue
                    if browsers:
                        return BrowserReadiness(True, recovery=attempted, browsers=browsers)
        except TimeoutError:
            pass
    return BrowserReadiness(False, "registration_missing", attempted)


async def check_browser_route(runtime, route, *, recover=False):
    """The status card and command admission run the same route probe."""
    failure = {"1": "headless_unavailable", "2": "native_unavailable",
               "3": "brave_unavailable", "4": "registration_unavailable"}[route]
    try:
        if route == "1":
            from tools.browser import probe_standalone_headless
            await asyncio.wait_for(probe_standalone_headless(), 6)
            return BrowserReadiness(True)
        if route == "2":
            ready = await _native_cli_ready(runtime)
            return BrowserReadiness(ready, "" if ready else failure)
        if route == "3":
            from tools.builtins import execute_web_search
            key = (runtime.backend_manager.secrets or {}).get("brave_api_key")
            if not key:
                return BrowserReadiness(False, "brave_key_missing")
            result = await asyncio.wait_for(execute_web_search(
                {"query": "Brave Search", "count": 1}, brave_api_key=key
            ), 4)
            ready = result.startswith(("Search results for:", "No results found for:"))
            return BrowserReadiness(ready, "" if ready else failure)
        return await asyncio.wait_for(_extension_readiness(runtime, recover=recover), 12)
    except Exception as exc:
        runtime.logger.warning("Browser route %s readiness probe failed (%s)", route, type(exc).__name__)
        return BrowserReadiness(False, failure, "recovery_unavailable" if recover and route == "4" else "")
