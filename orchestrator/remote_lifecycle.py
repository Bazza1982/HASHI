from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import signal
import ssl
import sys
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import yaml
except Exception:  # pragma: no cover - optional dependency fallback
    yaml = None

from orchestrator.runtime_defaults import DEFAULT_HASHI_REMOTE_PORT
from orchestrator.remote_endpoint_config import as_bool, resolve_remote_endpoint
from remote.local_http import local_http_hosts
from remote.runtime_identity import (
    configured_instance_id,
    pid_is_alive,
    read_runtime_claim,
    remove_runtime_claim,
)
from remote.supervisor_identity import resolve_supervisor_identity


_SYSTEMD_SERVICE_NAME_RE = re.compile(r"^[A-Za-z0-9_.@:-]+\.service$")
# A supervisor acknowledging ``start`` only proves that it accepted the job.
# Remote still has to import its Function closure, publish its ownership claim,
# and become ready.  Keep this bounded, but allow a normal cold start up to 20s.
_SUPERVISOR_HEALTH_ATTEMPTS = 80
_SUPERVISOR_HEALTH_INTERVAL_SECONDS = 0.25
bridge_logger = logging.getLogger("BridgeU.Bridge")


@dataclass(frozen=True)
class RemoteLifecycleSettings:
    root: Path
    enabled: bool
    supervised: bool
    disabled_path: Path
    port: int
    use_tls: bool
    backend: str


@dataclass(frozen=True)
class RemoteSupervisorInfo:
    instance_id: str
    service_name: str
    service_path: Path
    installed: bool
    declared_root: Path | None
    owns_root: bool
    valid_name: bool


def resolve_hashi_root(root: Path | str | None = None) -> Path:
    if root is not None:
        return Path(root).expanduser().resolve()
    env_root = os.getenv("HASHI_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    return Path(__file__).resolve().parent.parent


def disabled_state_path(root: Path | str | None = None) -> Path:
    return resolve_hashi_root(root) / "state" / "remote_disabled.json"


def _systemd_user_dir() -> Path:
    config_home = os.getenv("XDG_CONFIG_HOME")
    if config_home:
        return Path(config_home).expanduser() / "systemd" / "user"
    return Path.home() / ".config" / "systemd" / "user"


def _read_unit_working_directory(path: Path) -> Path | None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for raw_line in lines:
        line = raw_line.strip()
        if not line.startswith("WorkingDirectory="):
            continue
        value = line.split("=", 1)[1].strip()
        try:
            parts = shlex.split(value)
        except ValueError:
            return None
        if len(parts) != 1:
            return None
        # systemd escapes a literal percent as %% in unit directives.
        return Path(parts[0].replace("%%", "%")).expanduser().resolve()
    return None


def remote_supervisor_info(root: Path | str | None = None) -> RemoteSupervisorInfo:
    resolved_root = resolve_hashi_root(root)
    identity = resolve_supervisor_identity(
        resolved_root,
        instance_id=os.getenv("HASHI_INSTANCE_ID"),
    )
    service_name = str(
        os.getenv("HASHI_REMOTE_SERVICE_NAME") or identity.systemd_service_name
    ).strip()
    valid_name = bool(_SYSTEMD_SERVICE_NAME_RE.fullmatch(service_name))
    service_path = _systemd_user_dir() / service_name if valid_name else _systemd_user_dir()
    installed = valid_name and service_path.is_file()
    declared_root = _read_unit_working_directory(service_path) if installed else None
    return RemoteSupervisorInfo(
        instance_id=identity.instance_id,
        service_name=service_name,
        service_path=service_path,
        installed=installed,
        declared_root=declared_root,
        owns_root=bool(installed and declared_root == resolved_root),
        valid_name=valid_name,
    )


async def _control_windows_remote_supervisor(
    root: Path, *, action: str, code_root: Path,
) -> dict[str, Any]:
    identity = resolve_supervisor_identity(root)
    helper = code_root / "bin" / "hashi_remote_ctl.ps1"
    common = {"service_name": identity.windows_task_name}
    if not helper.is_file():
        return {"ok": False, "action": "supervisor_unavailable",
                "reason": f"Remote supervisor helper is missing at {helper}", **common}
    python = find_python(root)
    async def run(operation):
        command = ["powershell.exe", "-NoProfile", "-NonInteractive",
                   "-ExecutionPolicy", "Bypass", "-File", str(helper), operation,
                   "-HashiRoot", str(root), "-CodeRoot", str(code_root)]
        if python is not None:
            command.extend(["-Python", str(python)])
        process = await asyncio.create_subprocess_exec(
            *command, cwd=str(root), stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        return process.returncode, stdout.decode("utf-8", errors="replace").strip(), stderr.decode("utf-8", errors="replace").strip()
    try:
        status, output, error = await run("status")
        if status != 0:
            return {"ok": False,
                    "action": "supervisor_unavailable" if status == 2 else "supervisor_status_failed",
                    "reason": error or output or "Remote supervisor status is unavailable", **common}
        status, output, error = await run(action)
    except (FileNotFoundError, OSError) as exc:
        return {"ok": False, "action": "supervisor_control_unavailable",
                "reason": f"Remote supervisor control is unavailable: {type(exc).__name__}", **common}
    return {"ok": status == 0,
            "action": f"supervisor_{action}ed" if status == 0 and action != "stop"
                      else "supervisor_stopped" if status == 0 else f"supervisor_{action}_failed",
            "reason": (error or output) if status else None, "exit_code": status,
            "stdout": output, "stderr": error, **common}


async def control_remote_supervisor(
    root: Path | str | None,
    *,
    action: str,
    code_root: Path | str | None = None,
) -> dict[str, Any]:
    if action not in {"start", "stop", "restart"}:
        raise ValueError(f"unsupported Remote supervisor action: {action}")
    if sys.platform == "win32":
        return await _control_windows_remote_supervisor(
            resolve_hashi_root(root), action=action,
            code_root=resolve_hashi_root(code_root if code_root is not None else root),
        )
    info = remote_supervisor_info(root)
    common = {"supervisor": info, "service_name": info.service_name}
    if not info.valid_name:
        return {
            "ok": False,
            "action": "invalid_supervisor_name",
            "reason": f"invalid systemd service name: {info.service_name}",
            **common,
        }
    if not info.installed:
        return {
            "ok": False,
            "action": "supervisor_unavailable",
            "reason": f"per-instance supervisor is not registered at {info.service_path}",
            **common,
        }
    if not info.owns_root:
        declared = str(info.declared_root) if info.declared_root else "unknown"
        return {
            "ok": False,
            "action": "supervisor_root_mismatch",
            "reason": (
                f"refusing to control {info.service_name}: unit root {declared} "
                f"does not match {resolve_hashi_root(root)}"
            ),
            **common,
        }
    try:
        process = await asyncio.create_subprocess_exec(
            "systemctl",
            "--user",
            action,
            info.service_name,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
    except (FileNotFoundError, OSError) as exc:
        return {
            "ok": False,
            "action": "supervisor_control_unavailable",
            "reason": f"systemctl --user is unavailable: {type(exc).__name__}: {exc}",
            **common,
        }
    output = stdout.decode("utf-8", errors="replace").strip()
    error = stderr.decode("utf-8", errors="replace").strip()
    if process.returncode != 0:
        return {
            "ok": False,
            "action": f"supervisor_{action}_failed",
            "reason": error or output or f"systemctl exited {process.returncode}",
            "exit_code": process.returncode,
            "stdout": output,
            "stderr": error,
            **common,
        }
    return {
        "ok": True,
        "action": f"supervisor_{action}ed" if action != "stop" else "supervisor_stopped",
        "exit_code": process.returncode,
        "stdout": output,
        "stderr": error,
        **common,
    }


async def activate_remote_supervisor(
    root: Path | str | None,
    *, code_root: Path | str | None = None,
) -> dict[str, Any]:
    """Register, enable, and start the per-instance OS supervisor when supported."""
    resolved_root = resolve_hashi_root(root)
    info = remote_supervisor_info(resolved_root)
    identity = resolve_supervisor_identity(
        resolved_root,
        instance_id=os.getenv("HASHI_INSTANCE_ID"),
    )
    python = find_python(resolved_root)
    activation_env = dict(os.environ)
    if python is not None:
        activation_env["HASHI_REMOTE_PYTHON"] = str(python)
    if sys.platform.startswith("linux"):
        helper = resolved_root / "bin" / "hashi-remote-ctl.sh"
        command = ["bash", str(helper), "enable"]
        service_name = info.service_name
    elif sys.platform == "win32":
        source_root = resolve_hashi_root(code_root if code_root is not None else root)
        helper = source_root / "bin" / "hashi_remote_ctl.ps1"
        command = [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(helper),
            "enable",
            "-HashiRoot",
            str(resolved_root),
            "-CodeRoot",
            str(source_root),
        ]
        if python is not None:
            command.extend(["-Python", str(python)])
        service_name = identity.windows_task_name
    else:
        return {
            "ok": False,
            "action": "supervisor_activation_unsupported",
            "reason": (
                f"automatic Remote supervisor activation is unavailable on {sys.platform}; "
                "the bundled child lifecycle remains available"
            ),
            "supervisor": info,
            "service_name": info.service_name,
        }
    common = {"supervisor": info, "service_name": service_name}
    if not helper.is_file():
        return {
            "ok": False,
            "action": "supervisor_activation_unavailable",
            "reason": f"Remote supervisor activation helper is missing at {helper}",
            **common,
        }
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=str(resolved_root),
            env=activation_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
    except (FileNotFoundError, OSError) as exc:
        return {
            "ok": False,
            "action": "supervisor_activation_unavailable",
            "reason": f"Remote supervisor activation is unavailable: {type(exc).__name__}: {exc}",
            **common,
        }
    output = stdout.decode("utf-8", errors="replace").strip()
    error = stderr.decode("utf-8", errors="replace").strip()
    if process.returncode != 0:
        return {
            "ok": False,
            "action": "supervisor_activation_failed",
            "reason": error or output or f"activation helper exited {process.returncode}",
            "exit_code": process.returncode,
            "stdout": output,
            "stderr": error,
            **common,
        }
    return {
        "ok": True,
        "action": "supervisor_activated",
        "exit_code": process.returncode,
        "stdout": output,
        "stderr": error,
        **common,
    }


async def ensure_remote_restart_actuator(
    root: Path | str | None = None, *, code_root: Path | str | None = None,
) -> dict[str, Any]:
    """Refresh the exact-instance Windows privilege bridge for `/restart`."""

    resolved_root = resolve_hashi_root(root)
    if sys.platform != "win32":
        return {"ok": True, "action": "not_required"}
    source_root = resolve_hashi_root(code_root if code_root is not None else resolved_root)
    helper = source_root / "bin" / "hashi_restart_ctl.ps1"
    if not helper.is_file():
        return {
            "ok": False,
            "action": "restart_actuator_unavailable",
            "reason": f"fixed restart actuator helper is missing at {helper}",
        }
    command = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(helper),
        "ensure",
        "-HashiRoot",
        str(resolved_root),
        "-CodeRoot",
        str(source_root),
    ]
    python = find_python(source_root)
    if python is not None:
        command.extend(["-Python", str(python)])
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=str(source_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
    except (FileNotFoundError, OSError) as exc:
        return {
            "ok": False,
            "action": "restart_actuator_unavailable",
            "reason": f"fixed restart actuator is unavailable: {type(exc).__name__}: {exc}",
        }
    output = stdout.decode("utf-8", errors="replace").strip()
    error = stderr.decode("utf-8", errors="replace").strip()
    if process.returncode != 0:
        return {
            "ok": False,
            "action": "restart_actuator_registration_failed",
            "reason": error or output or f"actuator helper exited {process.returncode}",
            "exit_code": process.returncode,
        }
    return {
        "ok": True,
        "action": "restart_actuator_ready",
        "exit_code": process.returncode,
    }


def _load_remote_config(root: Path) -> dict[str, Any]:
    path = root / "remote" / "config.yaml"
    if not path.exists() or yaml is None:
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _as_bool(value: Any, default: bool) -> bool:
    """Thin alias: ``orchestrator.remote_endpoint_config.as_bool`` owns the rule."""

    return as_bool(value, default)


DEFAULT_REMOTE_CONFIG = """# HASHI Remote - written once on the first start of a machine.
# Plain HTTP on the LAN by default: a self-signed TLS listener makes Workbench's
# HTTP probe fail the handshake, which reads as "Remote is down" on a new host.
# Turn use_tls on only after a certificate is actually deployed.
server:
  port: %d
  use_tls: false
discovery:
  backend: lan
lifecycle:
  remote_enabled: true
  remote_supervised: true
"""


def ensure_default_remote_config(root: Path | str | None = None) -> Path | None:
    """Write the standard ``remote/config.yaml`` once; never touch an existing one."""

    base = resolve_hashi_root(root)
    path = base / "remote" / "config.yaml"
    if path.exists() or yaml is None:
        return None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(DEFAULT_REMOTE_CONFIG % DEFAULT_HASHI_REMOTE_PORT, encoding="utf-8")
    except OSError:
        return None
    return path



def _load_agents_config(root: Path) -> dict[str, Any]:
    path = root / "agents.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _resolve_remote_port(root: Path, data: dict[str, Any]) -> int:
    """Kept for callers that only want the port; the resolver owns the reading."""

    return int(resolve_remote_endpoint(root, data)["port"])


def load_settings(root: Path | str | None = None) -> RemoteLifecycleSettings:
    hashi_root = resolve_hashi_root(root)
    data = _load_remote_config(hashi_root)
    lifecycle = data.get("lifecycle") or {}
    server = data.get("server") or {}
    discovery = data.get("discovery") or {}
    return RemoteLifecycleSettings(
        root=hashi_root,
        enabled=_as_bool(lifecycle.get("remote_enabled", data.get("remote_enabled")), True),
        supervised=_as_bool(lifecycle.get("remote_supervised", data.get("remote_supervised")), True),
        disabled_path=disabled_state_path(hashi_root),
        port=_resolve_remote_port(hashi_root, data),
        use_tls=_as_bool(server.get("use_tls"), False),
        backend=str(discovery.get("backend") or "lan"),
    )


def read_disabled_state(root: Path | str | None = None) -> dict[str, Any] | None:
    path = disabled_state_path(root)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {
            "disabled": True,
            "disabled_by": "unknown",
            "reason": "invalid disabled state file",
            "path": str(path),
        }
    if isinstance(data, dict) and data.get("disabled"):
        data.setdefault("path", str(path))
        return data
    return None


def write_disabled_state(
    root: Path | str | None = None,
    *,
    disabled_by: str = "operator",
    reason: str = "manual /remote off",
) -> Path:
    path = disabled_state_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    state = {
        "disabled": True,
        "disabled_at": datetime.now(timezone.utc).isoformat(),
        "disabled_by": disabled_by,
        "reason": reason,
    }
    path.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    return path


def clear_disabled_state(root: Path | str | None = None) -> bool:
    path = disabled_state_path(root)
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False


def find_python(root: Path) -> Path | None:
    candidates = [
        Path(sys.executable),
        root / ".venv-wsl" / "bin" / "python3",
        root / ".venv" / "bin" / "python3",
        root / ".venv" / "Scripts" / "python.exe",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def build_child_command(settings: RemoteLifecycleSettings) -> list[str]:
    python = find_python(settings.root)
    if python is None:
        raise FileNotFoundError("No Python interpreter found for Hashi Remote")
    # A bundled Remote may run from the sealed Functions runtime.  Keep that
    # installation immutable: runtime-created bytecode would invalidate its
    # qualified file closure before another Agent Worker can start.
    cmd = [str(python), "-B", "-m", "remote", "--hashi-root", str(settings.root), "--port", str(settings.port)]
    control_root = str(os.environ.get("HASHI_REMOTE_CONTROL_ROOT") or "").strip()
    if control_root:
        cmd.extend(["--control-hashi-root", str(Path(control_root).expanduser().resolve())])
    if not settings.use_tls:
        cmd.append("--no-tls")
    if settings.backend in {"lan", "tailscale", "both"}:
        cmd.extend(["--discovery", settings.backend])
    return cmd


async def _start_child_remote(
    settings: RemoteLifecycleSettings,
    *,
    supervisor_fallback: dict[str, Any] | None = None,
    code_root: Path | str | None = None,
) -> dict[str, Any]:
    cmd = build_child_command(settings)
    log_path = settings.root / "tmp" / "hashi_remote_startup.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_handle = log_path.open("ab")
    # The shared Functions process owns its process group during hot handoff.
    # A bundled Remote must outlive that group just like a supervised Remote.
    process_options = {"start_new_session": True} if os.name != "nt" else {}
    if code_root is not None:
        child_env = dict(os.environ)
        child_env["PYTHONPATH"] = str(resolve_hashi_root(code_root))
        process_options["env"] = child_env
    try:
        process = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(settings.root),
            stdout=log_handle,
            stderr=log_handle,
            **process_options,
        )
    finally:
        log_handle.close()
    result = {
        "ok": True,
        "action": "started_child_fallback" if supervisor_fallback else "started_child",
        "pid": process.pid,
        "process": process,
        "log_path": log_path,
        "settings": settings,
    }
    if supervisor_fallback:
        result.update(
            {
                "service_name": str(supervisor_fallback.get("service_name") or ""),
                "supervisor_fallback": supervisor_fallback,
            }
        )
    owned = await _wait_for_owned_remote(settings)
    if owned is None:
        result.update(
            {
                "ok": False,
                "action": (
                    "started_child_fallback_unhealthy"
                    if supervisor_fallback
                    else "started_child_unhealthy"
                ),
                "reason": (
                    "Remote child was launched but did not publish owned health "
                    f"on configured port {settings.port}"
                ),
            }
        )
    else:
        result.update(owned)
        if owned.get("remote_ready") is False:
            result.update(
                {
                    "ok": False,
                    "action": (
                        "started_child_fallback_degraded"
                        if supervisor_fallback
                        else "started_child_degraded"
                    ),
                    "reason": (
                        "Remote child is reachable but discovery or trusted "
                        "handshaking is degraded"
                    ),
                }
            )
    return result


async def _wait_for_owned_remote(
    settings: RemoteLifecycleSettings,
) -> dict[str, Any] | None:
    last_owned = None
    for _attempt in range(_SUPERVISOR_HEALTH_ATTEMPTS):
        owned = await _find_owned_remote(settings)
        if owned and owned.get("remote_ready") is not False:
            return owned
        if owned:
            last_owned = owned
        await asyncio.sleep(_SUPERVISOR_HEALTH_INTERVAL_SECONDS)
    return last_owned


async def inspect_remote(root: Path | str | None = None) -> dict[str, Any]:
    """Return current Remote lifecycle health without starting or stopping it."""

    settings = load_settings(root)
    disabled = read_disabled_state(settings.root)
    if not settings.enabled:
        return {
            "ok": False,
            "action": "skipped",
            "reason": "remote_enabled=false",
            "settings": settings,
        }
    if disabled:
        return {
            "ok": False,
            "action": "skipped",
            "reason": "remote explicitly disabled",
            "disabled": disabled,
            "settings": settings,
        }

    owned = await _find_owned_remote(settings)
    if owned is None:
        return {
            "ok": False,
            "action": "not_running",
            "reason": f"No owned HASHI Remote endpoint is reachable on port {settings.port}",
            "settings": settings,
        }

    ready = owned.get("remote_ready") is not False
    return {
        "ok": ready,
        "action": "already_running" if ready else "already_running_degraded",
        "reason": (
            "Remote process is reachable"
            if ready
            else "Remote process is reachable but discovery or trusted handshaking is degraded"
        ),
        "settings": settings,
        **owned,
    }


async def ensure_remote_started(
    root: Path | str | None = None, *, code_root: Path | str | None = None,
) -> dict[str, Any]:
    settings = load_settings(root)
    source_options = {"code_root": code_root} if code_root is not None else {}
    disabled = read_disabled_state(settings.root)
    if not settings.enabled:
        return {"ok": False, "action": "skipped", "reason": "remote_enabled=false", "settings": settings}
    if disabled:
        return {"ok": False, "action": "skipped", "reason": "remote explicitly disabled", "disabled": disabled, "settings": settings}
    created = ensure_default_remote_config(settings.root)
    if created is not None:
        # Re-read so the file just written is the one this start uses.
        settings = load_settings(root)
    owned = await _find_owned_remote(settings)
    if owned:
        result = {"ok": True, "action": "already_running", "settings": settings, **owned}
        if owned.get("remote_ready") is False:
            result.update(
                {
                    "ok": False,
                    "action": "already_running_degraded",
                    "reason": "Remote process is reachable but discovery or trusted handshaking is degraded",
                }
            )
        return result
    # Fixed task/supervisor deployment is an activation concern.  A healthy
    # process returns above without task registration, PowerShell, service
    # refresh or any other lifecycle side effect.
    actuator = await ensure_remote_restart_actuator(settings.root, **source_options)
    if not actuator.get("ok") and actuator.get("action") != "restart_actuator_unavailable":
        bridge_logger.warning(
            "Fixed HASHI restart actuator could not be refreshed: %s",
            actuator.get("reason") or actuator.get("action"),
        )
    if settings.supervised:
        control = await control_remote_supervisor(settings.root, action="start", **source_options)
        if not control.get("ok") and control.get("action") == "supervisor_unavailable":
            control = await activate_remote_supervisor(settings.root, **source_options)
        if control.get("ok"):
            owned = await _wait_for_owned_remote(settings)
            if owned:
                result = {
                    **control,
                    "ok": True,
                    "action": "started_supervisor",
                    "settings": settings,
                    **owned,
                }
                if owned.get("remote_ready") is False:
                    result.update(
                        {
                            "ok": False,
                            "action": "started_supervisor_degraded",
                            "reason": "Remote started but discovery or trusted handshaking is degraded",
                        }
                    )
                return result
            return {
                **control,
                "ok": False,
                "action": "supervisor_started_unhealthy",
                "reason": (
                    f"{control.get('service_name')} started but Remote did not become "
                    f"healthy on configured port {settings.port}"
                ),
                "settings": settings,
            }

        if control.get("action") in {
            "invalid_supervisor_name",
            "supervisor_root_mismatch",
            "supervisor_start_failed",
            "supervisor_status_failed",
        }:
            return {**control, "settings": settings}

        # Remote is bundled with HASHI. A missing or unavailable OS supervisor
        # must not make the feature disappear from an otherwise valid install.
        # Preserve the supervisor failure as diagnostics and start the normal
        # child lifecycle for this session.
        owned = await _find_owned_remote(settings)
        if owned:
            result = {
                "ok": True,
                "action": "already_running",
                "settings": settings,
                "service_name": str(control.get("service_name") or ""),
                "supervisor_fallback": control,
                **owned,
            }
            if owned.get("remote_ready") is False:
                result.update(
                    {
                        "ok": False,
                        "action": "already_running_degraded",
                        "reason": "Remote process is reachable but discovery or trusted handshaking is degraded",
                    }
                )
            return result
        try:
            return await _start_child_remote(
                settings,
                supervisor_fallback=control,
                **source_options,
            )
        except (FileNotFoundError, OSError) as exc:
            return {
                **control,
                "ok": False,
                "action": "remote_activation_failed",
                "reason": (
                    f"Remote supervisor activation failed ({control.get('reason') or 'unknown'}); "
                    f"bundled child activation also failed: {type(exc).__name__}: {exc}"
                ),
                "settings": settings,
            }
    return await _start_child_remote(settings, **source_options)


async def stop_remote(
    root: Path | str | None = None, *, code_root: Path | str | None = None,
) -> dict[str, Any]:
    """Stop the owned Remote process without changing the persisted on/off state."""
    settings = load_settings(root)
    owned = await _find_owned_remote(settings)
    claim = read_runtime_claim(settings.root)
    supervisor_stop = None
    supervisor_requested = bool(settings.supervised or (claim or {}).get("supervised"))
    if supervisor_requested:
        info = remote_supervisor_info(settings.root)
        if sys.platform == "win32" or (info.installed and info.owns_root):
            source_options = {"code_root": code_root} if code_root is not None else {}
            control = await control_remote_supervisor(settings.root, action="stop", **source_options)
            if control.get("ok"):
                supervisor_stop = control
                owned_pid = _owned_remote_pid(owned)
                if owned is None or (
                    owned_pid is not None and not pid_is_alive(owned_pid)
                ):
                    if owned_pid is not None:
                        remove_runtime_claim(settings.root, pid=owned_pid)
                    return {**control, "settings": settings}
                # A registered supervisor may coexist with a child fallback.
                # Once the supervisor is stopped, continue through the exact
                # instance claim so that fallback process cannot be orphaned.
            elif owned and (
                bool((claim or {}).get("supervised"))
                or control.get("action") not in {"supervisor_unavailable", "supervisor_control_unavailable"}
            ):
                return {**control, "settings": settings}
    if not owned:
        return {"ok": True, "action": "already_stopped", "settings": settings}
    if not isinstance(claim, dict):
        return {
            "ok": False,
            "action": "remote_stop_unavailable",
            "reason": "owned Remote is healthy but has no runtime claim",
            "settings": settings,
        }
    expected_id = configured_instance_id(settings.root).upper()
    actual_id = str(claim.get("instance_id") or "").strip().upper()
    claim_root = str(claim.get("root") or "").strip()
    try:
        root_matches = Path(claim_root).expanduser().resolve() == settings.root
    except (OSError, RuntimeError):
        root_matches = False
    try:
        pid = int(claim.get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    if not root_matches or actual_id != expected_id or pid <= 0:
        return {
            "ok": False,
            "action": "remote_stop_refused",
            "reason": "runtime claim does not match this HASHI root and instance",
            "settings": settings,
        }
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        remove_runtime_claim(settings.root, pid=pid)
        return {"ok": True, "action": "already_stopped", "settings": settings}
    except OSError as exc:
        return {
            "ok": False,
            "action": "remote_stop_failed",
            "reason": f"could not stop owned Remote PID {pid}: {type(exc).__name__}: {exc}",
            "settings": settings,
        }
    for _attempt in range(50):
        if not pid_is_alive(pid):
            remove_runtime_claim(settings.root, pid=pid)
            return {
                "ok": True,
                "action": "child_stopped",
                "pid": pid,
                "settings": settings,
                "supervisor_stop": supervisor_stop,
            }
        await asyncio.sleep(0.1)
    return {
        "ok": False,
        "action": "remote_stop_timed_out",
        "reason": f"owned Remote PID {pid} did not stop within 5 seconds",
        "pid": pid,
        "settings": settings,
    }


def _owned_remote_pid(result: dict[str, Any] | None) -> int | None:
    health = (result or {}).get("health") or {}
    instance = health.get("instance") or {}
    claim = instance.get("runtime_claim") or {}
    try:
        pid = int(claim.get("pid") or (result or {}).get("pid") or 0)
    except (TypeError, ValueError):
        return None
    return pid or None


async def _find_owned_remote(settings: RemoteLifecycleSettings) -> dict[str, Any] | None:
    expected_id = configured_instance_id(settings.root).upper()
    claim = read_runtime_claim(settings.root)
    ports: list[int] = []
    if claim:
        try:
            ports.append(int(claim.get("port") or 0))
        except Exception:
            pass
    ports.append(settings.port)
    ports = [port for index, port in enumerate(ports) if port > 0 and port not in ports[:index]]

    for port in ports:
        for host in local_http_hosts():
            health = await _fetch_remote_health(
                host,
                port,
                use_tls=settings.use_tls,
            )
            if not health:
                continue
            instance = health.get("instance") or {}
            actual_id = str(instance.get("instance_id") or "").strip().upper()
            runtime_claim = instance.get("runtime_claim") or {}
            claim_root = str(runtime_claim.get("root") or "").strip()
            root_matches = not claim_root or Path(claim_root).expanduser().resolve() == settings.root
            if actual_id == expected_id and root_matches:
                discovery = health.get("discovery") if isinstance(health.get("discovery"), dict) else {}
                discovery_state = str(discovery.get("state") or discovery.get("readiness") or "legacy")
                remote_ready = str(health.get("status") or "ready") == "ready"
                return {
                    "port": port,
                    "health": health,
                    "health_host": host,
                    "remote_ready": remote_ready,
                    "remote_state": str(health.get("status") or "ready"),
                    "discovery": discovery,
                    "discovery_state": discovery_state,
                    "trust_state": str(discovery.get("trust_state") or "unknown"),
                }
    if claim and not pid_is_alive(claim.get("pid")):
        remove_runtime_claim(settings.root)
    return None


async def _fetch_remote_health(
    host: str,
    port: int,
    *,
    use_tls: bool = False,
) -> dict[str, Any] | None:
    schemes = ("https", "http") if use_tls else ("http",)
    for scheme in schemes:
        url = f"{scheme}://{host}:{int(port)}/health"
        try:
            result = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda target=url, tls=scheme == "https": _fetch_json(
                    target,
                    allow_self_signed=tls,
                ),
            )
        except Exception:
            continue
        if result is not None:
            return result
    return None


async def fetch_remote_health(
    host: str,
    port: int,
    *,
    use_tls: bool = False,
) -> dict[str, Any] | None:
    """Public Remote ``/health`` probe shared with reboot catch-up verification."""

    return await _fetch_remote_health(host, port, use_tls=use_tls)


def _fetch_json(
    url: str,
    *,
    allow_self_signed: bool = False,
) -> dict[str, Any] | None:
    context = ssl._create_unverified_context() if allow_self_signed else None
    with urllib.request.urlopen(url, timeout=0.8, context=context) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data if isinstance(data, dict) else None


async def _is_port_open(host: str, port: int) -> bool:
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, int(port)), timeout=0.5)
    except Exception:
        return False
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:
        pass
    return True
# HASHI-Fingerprint: hfp_c8333dab05fd432aaa6fe8d4e57c4293
