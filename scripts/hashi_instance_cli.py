#!/usr/bin/env python3
"""Stable npm-facing HASHI command and multi-instance control surface."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Sequence


CODE_ROOT = Path(__file__).resolve().parent.parent
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

from scripts.terminal_support import record_effect, record_instance  # noqa: E402
from tools.terminal_environment import has_interactive_input  # noqa: E402

from tools.instance_registry import (  # noqa: E402
    InstanceRegistry,
    InstanceRegistryError,
    InstanceSelectionError,
    configured_identity,
)

EXIT_USAGE = 64
EXIT_NOT_READY = 69
EXIT_BUSY = 75
EXIT_RUNTIME = 78
DEFAULT_START_TIMEOUT_SECONDS = 45.0


class TerminalSubparsers(argparse._SubParsersAction):
    def add_parser(self, name, **kwargs):
        kwargs.setdefault("description", kwargs.get("help"))
        return super().add_parser(name, **kwargs)


class TerminalParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("formatter_class", argparse.ArgumentDefaultsHelpFormatter)
        super().__init__(*args, **kwargs)
        self.register("action", "parsers", TerminalSubparsers)

    def error(self, message):
        raise TerminalUsageError(message)


class TerminalUsageError(ValueError):
    pass


def _timeout(value):
    try:
        parsed = int(value)
        if 1 <= parsed <= 300:
            return parsed
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("timeout must be an integer from 1 to 300")


def _lines(value):
    try:
        parsed = int(value)
        if 1 <= parsed <= 10000:
            return parsed
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("lines must be an integer from 1 to 10000")


def _release_timeout(value):
    try:
        parsed = int(value)
        if 60 <= parsed <= 900:
            return parsed
    except ValueError:
        pass
    raise argparse.ArgumentTypeError(
        "release timeout must be an integer from 60 to 900"
    )


def _normalize_args(argv):
    if argv[:1] == ["--complete"]:
        return argv
    globals_, rest, targets = [], [], []
    iterator = iter(argv)
    for token in iterator:
        key, equals, value = token.partition("=")
        if key in {"--instance", "-i", "--lang"}:
            if not equals:
                value = next(iterator, None)
            if value is None:
                raise TerminalUsageError("Missing value for " + key)
            if key in {"--instance", "-i"}:
                targets.append(value.casefold())
                key = "--instance"
            globals_.extend((key, value))
        elif token in {"--json", "--no-color", "--non-interactive", "--verbose"}:
            globals_.append(token)
        else:
            rest.append("version" if token == "--version" else token)
    if len(set(targets)) > 1:
        raise TerminalUsageError("Conflicting instance targets")
    return globals_ + rest


def _parser() -> argparse.ArgumentParser:
    parser = TerminalParser(
        prog="hashi",
        description="One HASHI program, with isolated named instances.",
    )
    parser.add_argument("-i", "--instance", help="Select an exact registered instance name.")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable output.")
    parser.add_argument("--complete", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    parser.add_argument("--lang", choices=("auto", "zh", "en"), default="auto")
    parser.add_argument("--no-color", action="store_true")
    parser.add_argument("--non-interactive", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    commands = parser.add_subparsers(dest="command")
    start = commands.add_parser("start", help="Start the selected instance in the background.")
    start.add_argument("--timeout", type=_timeout, default=45, help="Readiness wait in seconds (1-300); timeout does not kill the process.")
    tui = commands.add_parser("tui", help="Open the terminal UI for the selected instance.")
    tui.add_argument("--attach-only", action="store_true", help="Connect without starting or configuring the instance.")
    status = commands.add_parser("status", help="Show selected instance and live process state.")
    status.add_argument("--all", action="store_true")
    status.add_argument("--check", action="store_true")
    stop = commands.add_parser("stop", help="Gracefully stop an idle selected instance.")
    stop.add_argument("--timeout", type=_timeout, default=30, help="Graceful stop wait in seconds (1-300); no forced termination.")
    for name, description in (
        ("update", "Update source and adopt it; --stage-only prepares without restarting."),
        ("deploy", "Prepare the latest source without restarting; wait for user adoption."),
    ):
        release = commands.add_parser(name, help=description)
        release.add_argument(
            "--confirm", required=True, metavar="INSTANCE",
            help="Exact selected instance name; update without --stage-only restarts Core and Remote.",
        )
        release.add_argument("--remote", default="origin", help="Git remote to fetch.")
        release.add_argument("--branch", default="main", help="Remote branch to prepare.")
        release.add_argument(
            "--timeout", type=_release_timeout, default=300,
            help="Qualification/adoption wait in seconds (60-900).",
        )
        if name == "update":
            release.add_argument("--stage-only", action="store_true",
                                 help="Prepare source only; never restart or reload anything.")
        else:
            release.set_defaults(stage_only=True)
    commands.add_parser("onboard", help="Open local connection or Hashiko assistance.")
    commands.add_parser("ui", help="Open an installed external HASHI UI.")
    help_parser = commands.add_parser("help", help="Show this help.")
    help_parser.add_argument("topic", nargs="*")
    help_parser.add_argument("--all", action="store_true")
    commands.add_parser("version", help="Show installed and selected runtime versions.")
    commands.add_parser("doctor", help="Inspect installation and local health without changing it.")
    logs = commands.add_parser("logs", help="Read sanitized instance runtime logs.")
    logs.add_argument("--lines", type=_lines, default=100)
    logs.add_argument("-f", "--follow", action="store_true")
    logs.add_argument("--agent")
    completion = commands.add_parser("completion", help="Print shell completion; profiles are not changed.")
    completion.add_argument("shell", choices=("powershell", "bash", "zsh", "fish"))

    instance = commands.add_parser("instance", help="Manage isolated instances.")
    instance_commands = instance.add_subparsers(dest="instance_command", required=True)

    create = instance_commands.add_parser("create", help="Create or register an instance.")
    create.add_argument("name")
    create.add_argument(
        "--from",
        dest="source_root",
        type=Path,
        help="Register an existing HASHI Git/program root without changing it.",
    )
    create.add_argument(
        "--home",
        type=Path,
        help="Existing bridge home (requires --from; defaults to that code root).",
    )
    create.add_argument(
        "--bind",
        type=Path,
        help="Bind this directory (and descendants) to the instance.",
    )
    create.add_argument("--default", action="store_true", help="Make it the default.")

    instance_commands.add_parser("list", help="List registered instances.")
    default = instance_commands.add_parser("default", help="Set the default instance.")
    default.add_argument("name", nargs="?")
    bind = instance_commands.add_parser("bind", help="Bind a directory to an instance.")
    bind.add_argument("name")
    bind.add_argument("path", nargs="?", type=Path, default=Path.cwd())
    unbind = instance_commands.add_parser("unbind", help="Remove a directory binding without deleting files.")
    unbind.add_argument("path", nargs="?", type=Path)
    remove = instance_commands.add_parser(
        "remove", help="Unregister and retain recoverable data by default."
    )
    remove.add_argument("name")
    remove.add_argument("--purge", action="store_true")
    remove.add_argument("--confirm")
    restore = instance_commands.add_parser(
        "restore", help="Restore the newest recoverable removal."
    )
    restore.add_argument("name")
    adopt = instance_commands.add_parser(
        "adopt", help="Explicitly adopt the installed program version."
    )
    adopt.add_argument("name")
    return parser


def _emit(value: Any, *, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(value, ensure_ascii=False, sort_keys=True))
    elif isinstance(value, str):
        print(value)
    else:
        print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def _validate_environment_path(path: Path) -> None:
    rendered = str(path)
    if sys.platform == "win32" and rendered.casefold().startswith(
        ("\\\\wsl$\\", "\\\\wsl.localhost\\")
    ):
        raise InstanceRegistryError(
            "A Windows HASHI command cannot launch a WSL checkout. Run hashi inside WSL."
        )
    if sys.platform != "win32" and path.suffix.casefold() == ".exe":
        raise InstanceRegistryError(
            "A POSIX/WSL HASHI command cannot adopt a Windows executable runtime."
        )


def _prepared_role_candidates(code_root: Path) -> list[list[str]]:
    """Installer catalogue only; management Python cannot select Core."""
    from tools.instance_registry import default_data_root
    values = []
    if code_root.name == "hashi" and code_root.parent.name == "app":
        bundled = code_root.parent.parent / "runtime/functions"
        values.append([str(bundled / ("python.exe" if sys.platform == "win32" else "bin/python3"))])
    try:
        version = json.loads((code_root / "package.json").read_text(encoding="utf-8"))["version"]
        if (not isinstance(version, str) or not version or "/" in version
                or chr(92) in version or version in {".", ".."}):
            raise ValueError("Invalid installed program version")
        version_root = default_data_root() / "runtimes" / version
        record = json.loads((version_root / "active.json").read_text(encoding="utf-8"))
        candidate = Path(record["python"])
        if (record.get("schema_version") == 1 and record.get("program_version") == version
                and candidate.is_absolute() and candidate.is_file()
                and candidate.resolve().is_relative_to(version_root.resolve())):
            values.append([str(candidate)])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return values


def _runtime_candidates(code_root: Path) -> list[list[str]]:
    values: list[list[str]] = list(_prepared_role_candidates(code_root))
    explicit = str(os.environ.get("HASHI_PYTHON") or "").strip()
    if explicit:
        values.append([explicit])
    if sys.platform == "win32":
        values.extend(
            [
                [str(code_root / "python" / "python.exe")],
                [str(code_root / ".venv" / "Scripts" / "python.exe")],
            ]
        )
    else:
        values.extend(
            [
                [str(code_root / "python" / "bin" / "python3")],
                [str(code_root / ".venv-wsl" / "bin" / "python")],
                [str(code_root / ".venv" / "bin" / "python")],
            ]
        )
    values.append([sys.executable])
    values.append(["python3.12"])
    if sys.platform == "win32":
        values.append(["py", "-3.12"])
    values.extend([["python3"], ["python"]])
    unique: list[list[str]] = []
    seen: set[tuple[str, ...]] = set()
    for command in values:
        key = tuple(command)
        if key not in seen:
            unique.append(command)
            seen.add(key)
    return unique


def _without_bytecode(command: list[str]) -> list[str]:
    """Every management child must leave sealed Python installations unchanged."""
    return list(command) if "-B" in command else [*command, "-B"]


def _select_runtime(code_root: Path, *, full: bool = True) -> list[str]:
    _validate_environment_path(code_root)
    check = code_root / "scripts" / "check_runtime_contract.py"
    if not check.is_file():
        raise InstanceRegistryError(f"Runtime contract checker is missing: {check}")
    for command in _runtime_candidates(code_root):
        executable = command[0]
        if ("/" in executable or "\\" in executable) and not Path(executable).is_file():
            continue
        try:
            _validate_environment_path(Path(executable))
            args = [*_without_bytecode(command), str(check), "--code-root", str(code_root)]
            if not full:
                args.append("--runtime-only")
            checked = subprocess.run(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError, InstanceRegistryError):
            continue
        if checked.returncode == 0:
            return _without_bytecode(command)
    kind = "runtime and dependency lock" if full else "runtime"
    raise InstanceRegistryError(
        f"No approved CPython 3.12.13 {kind} is available for {code_root}."
    )


def _select_core_runtime(code_root: Path, *, with_functions=False):
    # An explicit rollback to the known coupled release keeps its own launcher.
    # For role-aware source, no environment/Agent variable can select Core.
    metadata = code_root / "pyproject.toml"
    if metadata.is_file():
        import tomllib
        try:
            values = tomllib.loads(metadata.read_text(encoding="utf-8"))
            roles = values.get("tool", {}).get("hashi", {}).get("runtime", {})
        except (OSError, ValueError) as exc:
            raise InstanceRegistryError("Program runtime policy is invalid") from exc
    else:
        roles = {}
    if "core-host-lock" not in roles:
        legacy = _select_runtime(code_root, full=True)
        return (legacy, legacy) if with_functions else legacy
    checker = code_root / "scripts/check_runtime_selection.py"
    if not checker.is_file():
        raise InstanceRegistryError("Qualified Core launcher is missing")
    failures = []
    for runtime in _prepared_role_candidates(code_root):
        try:
            _validate_environment_path(Path(runtime[0]))
            result = subprocess.run(
                [*runtime, "-I", "-B", str(checker), "--code-root", str(code_root), "--core-command"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, timeout=180, check=False)
            if result.returncode:
                details = (result.stderr or result.stdout or "").strip().splitlines()
                failures.append(details[-1][:700] if details else f"selector exited {result.returncode}")
                continue
            command = json.loads(result.stdout)
            if (not isinstance(command, list) or len(command) != 3
                    or command[1:] != ["-I", "-B"] or not isinstance(command[0], str)
                    or not Path(command[0]).is_absolute() or not Path(command[0]).is_file()):
                continue
            _validate_environment_path(Path(command[0]))
            return (command, runtime) if with_functions else command
        except (OSError, ValueError, subprocess.SubprocessError, InstanceRegistryError) as exc:
            failures.append(f"{type(exc).__name__}: {exc}"[:700])
            continue
    detail = "; ".join(dict.fromkeys(failures))
    raise InstanceRegistryError(
        "No installer-qualified independent Core/Functions pair is available"
        + (f": {detail}" if detail else "")
    )


def _config_path(record: dict[str, Any], code_root: Path) -> Path:
    home = Path(record["bridge_home"])
    local = home / "agents.json"
    return local if local.is_file() else code_root / "agents.json"


def _is_provisioned(record: dict[str, Any], code_root: Path) -> bool:
    try:
        payload = json.loads(_config_path(record, code_root).read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    return isinstance(payload, dict) and bool(payload.get("agents"))


def _instance_paths(record: dict[str, Any]) -> tuple[Path, Path, Path]:
    home = Path(record["bridge_home"]).resolve()
    runtime_dir = home / "state" / "instance"
    return runtime_dir, runtime_dir / "process.lock", runtime_dir / "process.pid"


def _lock_is_held(path: Path) -> bool:
    if not path.is_file():
        return False
    handle = None
    try:
        handle = path.open("r+b")
        handle.seek(0)
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return False
    except (OSError, IOError):
        return True
    finally:
        if handle is not None:
            handle.close()


def _read_pid(path: Path) -> int | None:
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return int(value) if value.isdigit() and int(value) > 0 else None


def _nonnegative_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _telegram_only_local_services_ready(health: dict[str, Any]) -> bool:
    startup = health.get("startup")
    if not isinstance(startup, dict):
        return False
    if startup.get("phase") != "degraded" or startup.get("services_ready") is not True:
        return False
    for field in ("failed_agents", "pending_agents", "connecting_agents"):
        if type(startup.get(field)) is not int or startup[field] != 0:
            return False
    issues = startup.get("issues")
    if not isinstance(issues, list) or not issues:
        return False
    if any(
        not isinstance(issue, dict)
        or issue.get("code") != "agent_telegram_unavailable"
        or issue.get("severity") != "warning"
        for issue in issues
    ):
        return False
    workers = health.get("function_workers")
    return bool(workers) and isinstance(workers, list) and all(
        isinstance(worker, dict)
        and worker.get("phase") == "ACTIVE"
        and worker.get("alive") is True
        and worker.get("accepting") is True
        for worker in workers
    )


def _http_json(
    method: str,
    port: int,
    path: str,
    *,
    token: str = "",
    body: dict[str, Any] | None = None,
    timeout: float = 3.0,
) -> tuple[int, dict[str, Any]]:
    connection = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
    headers = {"Accept": "application/json"}
    payload = None
    if body is not None:
        payload = json.dumps(body, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["X-Workbench-Token"] = token
    try:
        connection.request(method, path, body=payload, headers=headers)
        response = connection.getresponse()
        raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise InstanceRegistryError("Local HASHI API response exceeded 1 MiB.")
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
        if not isinstance(parsed, dict):
            raise InstanceRegistryError("Local HASHI API returned non-object JSON.")
        return int(response.status), parsed
    finally:
        connection.close()


def _admin_token(record: dict[str, Any], code_root: Path) -> str:
    home = Path(record["bridge_home"])
    path = home / "secrets.json"
    if not path.is_file():
        path = code_root / "secrets.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return ""
    return str(payload.get("workbench_admin_token") or "") if isinstance(payload, dict) else ""


def inspect_instance(record: dict[str, Any], code_root: Path) -> dict[str, Any]:
    runtime_dir, lock_path, pid_path = _instance_paths(record)
    runtime_id, api_port, gateway_port = configured_identity(
        code_root, Path(record["bridge_home"])
    )
    lock_held = _lock_is_held(lock_path)
    health: dict[str, Any] | None = None
    health_error: str | None = None
    try:
        status, candidate = _http_json("GET", api_port, "/api/health")
        if status == 200 and candidate.get("ok") is True:
            health = candidate
        else:
            health_error = f"HTTP {status}"
    except Exception as exc:
        health_error = type(exc).__name__
    endpoint_matches = bool(
        health
        and str(health.get("instance_id") or "") == runtime_id
        and "workbench_port" in health
        and type(health.get("workbench_port")) is int
        and health.get("workbench_port") == api_port
    )
    agents: list[dict[str, Any]] = []
    agents_verified = False
    if endpoint_matches:
        try:
            status, payload = _http_json("GET", api_port, "/api/agents")
            raw_agents = payload.get("agents")
            if (
                status == 200
                and payload.get("ok") is True
                and isinstance(raw_agents, list)
            ):
                agents = [
                    dict(item)
                    for item in raw_agents
                    if isinstance(item, dict)
                ]
                agents_verified = all(
                    isinstance(item, dict)
                    and str(item.get("name") or item.get("id") or "").strip()
                    and isinstance(item.get("is_generating"), bool)
                    and type(item.get("queue_depth")) is int
                    and item.get("queue_depth") >= 0
                    and isinstance(item.get("active_transfer"), bool)
                    for item in raw_agents
                )
        except Exception:
            agents = []
    background_jobs: list[dict[str, Any]] = []
    background_jobs_verified = False
    if endpoint_matches:
        try:
            status, payload = _http_json(
                "GET",
                api_port,
                "/api/background-jobs?state=created,starting,running,cancel_requested&limit=200",
            )
            raw_jobs = payload.get("jobs")
            if (
                status == 200
                and payload.get("ok") is True
                and isinstance(raw_jobs, list)
            ):
                background_jobs = [
                    {
                        "job_id": str(item.get("job_id") or "unknown"),
                        "state": str(item.get("state") or "unknown"),
                        "agent": str(item.get("agent") or "unknown"),
                    }
                    for item in raw_jobs
                    if isinstance(item, dict)
                ]
                background_jobs_verified = all(
                    isinstance(item, dict)
                    and str(item.get("job_id") or "").strip()
                    and str(item.get("state") or "").strip()
                    for item in raw_jobs
                )
        except Exception:
            background_jobs = []
    busy_agents = [
        str(item.get("name") or item.get("id") or "unknown")
        for item in agents
        if item.get("is_generating") is True
        or _nonnegative_int(item.get("queue_depth")) > 0
        or item.get("active_transfer") is True
    ]
    agent_summaries = [
        {
            "name": str(item.get("name") or item.get("id") or "unknown"),
            "status": str(item.get("status") or "unknown"),
            "is_generating": bool(item.get("is_generating", False)),
            "queue_depth": _nonnegative_int(item.get("queue_depth")),
            "active_transfer": bool(item.get("active_transfer", False)),
            "worker_pid": _nonnegative_int(item.get("worker_pid")) or None,
            "generation_id": str(item.get("generation_id") or "") or None,
        }
        for item in agents
    ]
    busy_background_jobs = [item["job_id"] for item in background_jobs]
    activity_verified = agents_verified and background_jobs_verified
    return {
        "name": record["name"],
        "instance_id": runtime_id,
        "bridge_home": str(Path(record["bridge_home"]).resolve()),
        "code_root": str(code_root.resolve()),
        "api_port": api_port,
        "gateway_port": gateway_port,
        "runtime_dir": str(runtime_dir),
        "pid": _read_pid(pid_path),
        "lock_held": lock_held,
        "running": endpoint_matches and lock_held,
        "healthy": endpoint_matches,
        "foreign_endpoint": bool(health and not endpoint_matches),
        "health_error": health_error,
        "ready": health.get("ready") is True if endpoint_matches else False,
        "services_ready": (
            _telegram_only_local_services_ready(health)
            if endpoint_matches
            else False
        ),
        "busy": bool(busy_agents or busy_background_jobs),
        "busy_agents": busy_agents,
        "busy_background_jobs": busy_background_jobs,
        "activity_verified": activity_verified,
        "agents": agent_summaries,
        "background_jobs": background_jobs,
    }


def _launch_environment(record: dict[str, Any], code_root: Path) -> dict[str, str]:
    environment = os.environ.copy()
    # A selected instance owns its interpreter and source root. Inheriting a
    # different HASHI shell's Python import paths also imports its distribution
    # metadata and makes Core/isolated-Worker qualification disagree.
    environment.pop("PYTHONPATH", None)
    environment.pop("PYTHONHOME", None)
    environment.update(
        {
            "HASHI_INSTANCE_ID": str(record["instance_id"]),
            "BRIDGE_HOME": str(Path(record["bridge_home"]).resolve()),
            "BRIDGE_CODE_ROOT": str(code_root.resolve()),
            "PYTHONUNBUFFERED": "1",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    return environment


def run_onboarding(record: dict[str, Any], code_root: Path) -> int:
    runtime = _select_runtime(code_root, full=True)
    environment = _launch_environment(record, code_root)
    environment["HASHI_ONBOARD_NO_LAUNCH"] = "1"
    return subprocess.run(
        [*_without_bytecode(runtime), "-m", "tui.connection"],
        cwd=code_root,
        env=environment,
        check=False,
    ).returncode


def _selected_identity_matches(record: dict[str, Any], snapshot: dict[str, Any]) -> bool:
    expected = str(record["instance_id"]).strip().casefold()
    return str(snapshot.get("instance_id") or "").strip().casefold() == expected


def start_instance(
    registry: InstanceRegistry,
    record: dict[str, Any],
    *,
    quiet: bool = False,
    timeout: float = DEFAULT_START_TIMEOUT_SECONDS,
) -> int:
    code_root = registry.resolved_code_root(record)
    snapshot = inspect_instance(record, code_root)
    if not _selected_identity_matches(record, snapshot):
        print("INSTANCE_IDENTITY_MISMATCH: Configured instance differs from the selected target; start was not sent.", file=sys.stderr)
        return EXIT_BUSY
    if snapshot["running"]:
        if not quiet:
            print(f"HASHI instance {record['name']} is already running (PID {snapshot['pid']}).")
        return 0 if snapshot.get("ready") or snapshot.get("services_ready") else EXIT_BUSY
    if (
        snapshot["lock_held"]
        or snapshot.get("healthy")
        or snapshot["foreign_endpoint"]
    ):
        print(
            "Cannot start: the instance lock or configured API port belongs to an "
            "unverified process.",
            file=sys.stderr,
        )
        return EXIT_BUSY
    if record.get("managed") and record.get("adopted_program_version") != registry.program_version:
        print(
            f"Program {registry.program_version} is installed but instance {record['name']} "
            "has not adopted it. Run `hashi instance adopt "
            f"{record['name']}` while the instance is stopped.",
            file=sys.stderr,
        )
        return EXIT_NOT_READY
    if not _is_provisioned(record, code_root):
        print(f"ONBOARDING_REQUIRED: Instance {record['name']} needs a backend. Run `hashi --instance {record['name']} onboard`. Start was not sent.", file=sys.stderr)
        return EXIT_RUNTIME

    try:
        runtime = _select_core_runtime(code_root)
    except InstanceRegistryError as exc:
        print(f"HASHI runtime is incomplete: {exc}", file=sys.stderr)
        return EXIT_RUNTIME
    home = Path(record["bridge_home"]).resolve()
    log_path = home / "logs" / "hashi-cli.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_handle = log_path.open("ab", buffering=0)
    command = [*runtime, str(code_root / "main.py"), "--bridge-home", str(home)]
    options: dict[str, Any] = {
        "cwd": code_root,
        "env": _launch_environment(record, code_root),
        "stdin": subprocess.DEVNULL,
        "stdout": log_handle,
        "stderr": subprocess.STDOUT,
        "close_fds": True,
    }
    if sys.platform == "win32":
        options["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NO_WINDOW
        )
    else:
        options["start_new_session"] = True
    try:
        process = subprocess.Popen(command, **options)
        record_effect("start_requested")
    except OSError as exc:
        log_handle.close()
        print(f"Failed to start HASHI: {exc}", file=sys.stderr)
        return EXIT_NOT_READY
    finally:
        log_handle.close()

    deadline = time.monotonic() + max(1.0, timeout)
    while time.monotonic() < deadline:
        snapshot = inspect_instance(record, code_root)
        if not _selected_identity_matches(record, snapshot):
            print("START_IDENTITY_MISMATCH: Readiness belongs to another instance; process was not killed.", file=sys.stderr)
            return EXIT_BUSY
        if snapshot["running"] and (
            snapshot["ready"] or snapshot.get("services_ready") is True
        ):
            if not quiet:
                state = (
                    "ready"
                    if snapshot["ready"]
                    else "local services ready; Telegram unavailable"
                )
                print(
                    f"Started HASHI instance {record['name']} (PID {snapshot['pid']}, "
                    f"API 127.0.0.1:{snapshot['api_port']}; {state})."
                )
            return 0
        if process.poll() is not None:
            print(
                f"HASHI exited during startup with code {process.returncode}; see {log_path}.",
                file=sys.stderr,
            )
            return EXIT_NOT_READY
        time.sleep(0.25)
    print(f"START_TIMEOUT: Start was sent; readiness is unconfirmed. Process was not killed. Check `hashi status` and `hashi logs`; see {log_path}.", file=sys.stderr)
    return EXIT_BUSY


def _stop_processes(snapshot: dict[str, Any]) -> list[Any]:
    """Capture process identities before shutdown, including descendants that may be orphaned."""
    import psutil

    pids = {snapshot.get("pid"), *(agent.get("worker_pid") for agent in snapshot.get("agents", []))}
    pids = {pid for pid in pids if type(pid) is int and pid > 0}
    if snapshot.get("running") and (type(snapshot.get("pid")) is not int or snapshot["pid"] <= 0):
        raise RuntimeError("instance process identity is unavailable")
    captured = {}
    for pid in pids:
        try:
            process = psutil.Process(pid)
            for item in [process, *process.children(recursive=True)]:
                item.create_time()  # psutil's identity includes creation time, fencing PID reuse.
                captured[item.pid] = item
        except psutil.NoSuchProcess:
            continue
    return list(captured.values())


def _stop_remaining(record: dict[str, Any], snapshot: dict[str, Any], processes: list[Any]) -> list[str]:
    import psutil

    remaining = []
    if _lock_is_held(_instance_paths(record)[1]):
        remaining.append("instance lock")
    for process in processes:
        try:
            if process.is_running() and process.status() != psutil.STATUS_ZOMBIE:
                remaining.append(f"process {process.pid}")
        except psutil.NoSuchProcess:
            pass
        except psutil.AccessDenied:
            remaining.append(f"unverified process {process.pid}")
    # A supervisor may have started a new generation while the original exited.
    pid = _read_pid(_instance_paths(record)[2])
    if pid and pid not in {item.pid for item in processes} and psutil.pid_exists(pid):
        remaining.append(f"replacement process {pid}")
    ports = {snapshot.get(key, record.get(key)): key for key in ("api_port", "gateway_port")}
    # An unresponsive/full listener must not look released merely because connect() times out.
    # Inspect LISTEN sockets without taking ownership of or signalling any process.
    listening = {item.laddr.port for item in psutil.net_connections(kind="tcp")
                 if item.status == psutil.CONN_LISTEN and item.laddr}
    remaining.extend(key for port, key in ports.items()
                     if type(port) is int and port in listening)
    return remaining


def stop_instance(registry: InstanceRegistry, record: dict[str, Any], *, timeout: float = 30.0) -> int:
    code_root = registry.resolved_code_root(record)
    snapshot = inspect_instance(record, code_root)
    if not _selected_identity_matches(record, snapshot):
        print("INSTANCE_IDENTITY_MISMATCH: Stop target is unverified; no shutdown was sent.", file=sys.stderr)
        return EXIT_BUSY
    if not snapshot["lock_held"] and not snapshot["healthy"]:
        try:
            remaining = _stop_remaining(record, snapshot, _stop_processes(snapshot))
        except Exception:
            remaining = ["unverified process state"]
        if remaining:
            print("STOP_INCOMPLETE: Instance resources remain: " + ", ".join(remaining), file=sys.stderr)
            return EXIT_BUSY
        print(f"HASHI instance {record['name']} is already stopped.")
        return 0
    if not snapshot["running"]:
        print(
            "Refusing to stop: the process is locked but its identity and idle state "
            "cannot be verified through the local API.",
            file=sys.stderr,
        )
        return EXIT_BUSY
    if not snapshot["activity_verified"]:
        print(
            "Refusing to stop: live work/queue state could not be verified; no "
            "shutdown or force kill was attempted.",
            file=sys.stderr,
        )
        return EXIT_BUSY
    if snapshot["busy"]:
        reasons = [
            *(f"agent:{name}" for name in snapshot["busy_agents"]),
            *(
                f"background-job:{job_id}"
                for job_id in snapshot.get("busy_background_jobs", [])
            ),
        ]
        print(
            f"Instance {record['name']} is busy ({', '.join(reasons)}); "
            "stop was not sent and no "
            "work was cancelled.",
            file=sys.stderr,
        )
        return EXIT_BUSY
    try:
        processes = _stop_processes(snapshot)
    except Exception as exc:
        print(f"Refusing to stop: process ownership cannot be verified ({type(exc).__name__}).", file=sys.stderr)
        return EXIT_BUSY
    token = _admin_token(record, code_root)
    record_effect("stop_requested")
    try:
        status, payload = _http_json(
            "POST",
            snapshot["api_port"],
            "/api/admin/shutdown",
            token=token,
            body={"reason": "hashi-cli"},
            timeout=5.0,
        )
    except Exception as exc:
        record_effect("stop_acceptance", unknown=True)
        print(f"Stop response was unavailable: {type(exc).__name__}; acceptance is unknown.", file=sys.stderr)
        return EXIT_BUSY
    if status != 200 or payload.get("ok") is not True:
        print(
            f"Graceful stop was rejected (HTTP {status}); no force kill was attempted.",
            file=sys.stderr,
        )
        return EXIT_BUSY
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        try:
            remaining = _stop_remaining(record, snapshot, processes)
        except Exception:
            remaining = ["unverified process state"]
        if not remaining:
            print(f"Stopped HASHI instance {record['name']} gracefully.")
            return 0
        if time.monotonic() >= deadline:
            break
        time.sleep(min(.25, max(0.0, deadline - time.monotonic())))
    print(
        "STOP_INCOMPLETE: Shutdown was accepted but resources remain: "
        + ", ".join(remaining) + "; no force kill was attempted.",
        file=sys.stderr,
    )
    return EXIT_BUSY


def _selected_record(
    registry: InstanceRegistry,
    args: argparse.Namespace,
    *,
    invocation_cwd: Path,
) -> tuple[dict[str, Any], str]:
    result = registry.select(
        explicit=args.instance,
        cwd=invocation_cwd,
        interactive=has_interactive_input() and not args.non_interactive and not args.json,
    )
    record_instance(result[0]["name"])
    return result


def _status_output(
    registry: InstanceRegistry,
    record: dict[str, Any],
    source: str,
    *,
    as_json: bool,
) -> int:
    code_root = registry.resolved_code_root(record)
    snapshot = inspect_instance(record, code_root)
    snapshot["selection_source"] = source
    snapshot["managed"] = bool(record.get("managed"))
    snapshot["adopted_program_version"] = record.get("adopted_program_version")
    snapshot["installed_program_version"] = registry.program_version
    snapshot["update_pending"] = bool(
        record.get("managed")
        and record.get("adopted_program_version") != registry.program_version
    )
    if as_json:
        _emit(snapshot, as_json=True)
    else:
        if snapshot["running"]:
            if snapshot["ready"]:
                state = "running/ready"
            elif snapshot.get("services_ready") is True:
                state = "running/local-services-ready"
            else:
                state = "running/not-ready"
        elif snapshot["lock_held"]:
            state = "unverified/locked"
        elif snapshot["healthy"]:
            state = "unverified/api-without-lock"
        else:
            state = "stopped"
        print(f"Instance: {record['name']} ({snapshot['instance_id']})")
        print(f"Selected by: {source}")
        print(f"State: {state}")
        print(f"PID: {snapshot['pid'] or '-'}")
        print(f"Backend API: 127.0.0.1:{snapshot['api_port']}")
        print(f"Busy: {'yes' if snapshot['busy'] else 'no'}")
        if snapshot["running"] and not snapshot["activity_verified"]:
            print("Busy state: unverified (stop will fail closed)")
        if snapshot["update_pending"]:
            print(
                "Program update pending explicit adoption: "
                f"{record.get('adopted_program_version')} -> {registry.program_version}"
            )
    return 0


def _run_tui(registry: InstanceRegistry, record: dict[str, Any], *, attach_only=False) -> int:
    if attach_only:
        snapshot = inspect_instance(record, registry.resolved_code_root(record))
        started = 0 if snapshot.get("running") and (snapshot.get("ready") or snapshot.get("services_ready")) else EXIT_NOT_READY
    else:
        started = start_instance(registry, record, quiet=True)
    if started != 0:
        return started
    code_root = registry.resolved_code_root(record)
    runtime = _select_runtime(code_root, full=True)
    environment = _launch_environment(record, code_root)
    environment["HASHI_TUI_ATTACH_ONLY"] = "1"
    return subprocess.run(
        [*_without_bytecode(runtime), str(code_root / "tui.py")],
        cwd=code_root,
        env=environment,
        check=False,
    ).returncode


def _run_external_ui(registry: InstanceRegistry, record: dict[str, Any]) -> int:
    executable = str(os.environ.get("HASHI_UI_EXECUTABLE") or "").strip()
    selected = executable if executable and Path(executable).is_file() else shutil.which("hashi-ui")
    if not selected:
        print(
            "No external HASHI UI is installed. The retired Workbench is not bundled; "
            "install a compatible `hashi-ui` program first.",
            file=sys.stderr,
        )
        return EXIT_NOT_READY
    _validate_environment_path(Path(selected))
    started = start_instance(registry, record, quiet=True)
    if started != 0:
        return started
    code_root = registry.resolved_code_root(record)
    _, api_port, _ = configured_identity(code_root, Path(record["bridge_home"]))
    environment = _launch_environment(record, code_root)
    environment["HASHI_API_URL"] = f"http://127.0.0.1:{api_port}"
    return subprocess.run([selected], env=environment, check=False).returncode


def _handle_instance_command(
    registry: InstanceRegistry,
    args: argparse.Namespace,
    *,
    invocation_cwd: Path,
) -> int:
    command = args.instance_command
    if command == "create":
        record = registry.create(
            args.name,
            source_root=args.source_root,
            bridge_home=args.home,
            bind_path=args.bind,
            make_default=args.default,
        )
        record_instance(record["name"])
        record_effect("instance_registered")
        _emit(record, as_json=args.json)
        return 0
    if command == "list":
        records = registry.records()
        if args.json:
            _emit({"instances": records}, as_json=True)
        elif not records:
            print("No HASHI instances are registered.")
        else:
            for record in records:
                flags = []
                if record["default"]:
                    flags.append("default")
                flags.append("managed" if record["managed"] else record["source_kind"])
                if record["update_pending"]:
                    flags.append("update-pending")
                print(f"{record['name']}\t{record['instance_id']}\t{','.join(flags)}")
        return 0
    if command == "unbind":
        _emit(registry.unbind(args.path or invocation_cwd), as_json=args.json)
        return 0
    if command == "default":
        if not args.name:
            _emit({"default_instance": registry.load()["default_instance"]}, as_json=args.json)
            return 0
        record = registry.set_default(args.name)
        record_instance(record["name"])
        record_effect("default_updated")
        print(f"Default HASHI instance is now {record['name']}.")
        return 0
    if command == "bind":
        record = registry.bind(args.name, args.path or invocation_cwd)
        record_instance(record["name"])
        record_effect("binding_updated")
        print(f"Bound {Path(args.path or invocation_cwd).resolve()} to {record['name']}.")
        return 0
    if command == "restore":
        record = registry.restore(args.name)
        record_effect("instance_restored")
        print(f"Restored HASHI instance {record['name']} and its retained data.")
        return 0
    if command in {"remove", "adopt"}:
        record = registry.get(args.name)
        code_root = registry.resolved_code_root(record)
        snapshot = inspect_instance(record, code_root)
        if snapshot["lock_held"] or snapshot["healthy"]:
            print(
                f"Instance {record['name']} must be stopped before {command}.",
                file=sys.stderr,
            )
            return EXIT_BUSY
        if command == "adopt":
            adopted = registry.adopt(args.name)
            record_effect("program_adopted")
            print(
                f"Instance {adopted['name']} adopted program "
                f"{adopted['adopted_program_version']}."
            )
            return 0
        confirmation = args.confirm
        if args.purge and not confirmation and has_interactive_input() and not args.non_interactive and not args.json:
            confirmation = input(
                f"Type the exact instance name {record['name']!r} to permanently purge: "
            )
        removed = registry.remove(
            args.name,
            purge=args.purge,
            confirmation=confirmation,
        )
        record_effect("instance_purged" if removed.get("purged_at") else "instance_unregistered")
        if removed.get("purged_at"):
            print(f"Permanently purged managed instance {record['name']}.")
        else:
            print(
                f"Removed instance {record['name']} recoverably "
                f"(recovery id {removed['removal_id']})."
            )
        return 0
    raise InstanceRegistryError(f"Unsupported instance command: {command}")


def _main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(_normalize_args(list(argv) if argv is not None else sys.argv[1:]))
    if args.complete is not None:
        from scripts.terminal_support import completion_candidates
        print("\n".join(completion_candidates(parser, args.complete)))
        return 0
    if args.json and args.command in {None, "tui", "onboard", "ui"}:
        parser.error("--json is not supported by interactive commands")
    if args.command == "instance" and args.instance and getattr(args,"name",None) and args.instance.casefold() != args.name.casefold():
        parser.error("Conflicting instance targets")
    if args.command in {None,"tui","ui","onboard"} and args.non_interactive:
        parser.error("Interactive command is unavailable in --non-interactive mode")
    if args.command == "status" and args.all and args.instance:
        parser.error("--all and --instance cannot be combined")
    if args.command == "help":
        selected = parser
        for topic in args.topic:
            sub = next((a for a in selected._actions if isinstance(a, argparse._SubParsersAction)), None)
            if sub is None or topic not in sub.choices:
                parser.error("Unknown help topic: " + topic)
            selected = sub.choices[topic]
        selected.print_help()
        return 0
    program_root = Path(
        os.environ.get("HASHI_PROGRAM_ROOT") or CODE_ROOT
    ).expanduser().resolve()
    program_version = str(
        os.environ.get("HASHI_PROGRAM_VERSION") or "development"
    ).strip()
    invocation_cwd = Path(
        os.environ.get("HASHI_INVOCATION_CWD") or Path.cwd()
    ).expanduser().resolve()
    registry = InstanceRegistry(
        program_root=program_root,
        program_version=program_version,
    )
    try:
        if args.command == "version":
            data = {"installed_program_version": program_version}
            if args.instance:
                record, _ = _selected_record(registry, args, invocation_cwd=invocation_cwd)
                data["adopted_program_version"] = record.get("adopted_program_version")
                root = registry.resolved_code_root(record)
                snapshot = inspect_instance(record, root)
                data["running_version"] = None
                if snapshot.get("running"):
                    status, value = _http_json("GET", snapshot["api_port"], "/api/version", token=_admin_token(record, root))
                    if status == 200:
                        data["running_version"] = value
            _emit(data, as_json=args.json)
            return 0
        if args.command == "completion":
            from scripts.terminal_support import completion_script
            print(completion_script(parser, args.shell))
            return 0
        if args.command == "doctor":
            from scripts.terminal_support import doctor
            _emit(doctor(registry, inspect_instance), as_json=args.json)
            return 0
        if args.command == "instance":
            return _handle_instance_command(
                registry, args, invocation_cwd=invocation_cwd
            )

        records = registry.records()
        if args.command == "status" and args.all:
            snapshots = [inspect_instance(r, registry.resolved_code_root(r)) for r in records]
            _emit({"instances": snapshots}, as_json=args.json)
            return EXIT_NOT_READY if args.check and (not snapshots or not all(x.get("ready") for x in snapshots)) else 0
        if not records:
            if args.command == "status" and not args.instance:
                _emit({"instances": []}, as_json=args.json)
                return EXIT_NOT_READY if args.check else 0
            can_bootstrap = args.command in {None, "tui", "onboard"} and not getattr(args, "attach_only", False)
            if not can_bootstrap or not has_interactive_input() or args.non_interactive or args.json:
                raise InstanceSelectionError(
                    "No HASHI instance exists. Run interactive `hashi` or "
                    "`hashi instance create <name>`."
                )
            registry.create("default", make_default=True, bind_path=invocation_cwd)
        record, source = _selected_record(
            registry, args, invocation_cwd=invocation_cwd
        )
        command = args.command or "tui"
        if command == "logs":
            from scripts.terminal_support import stream_logs
            return stream_logs(record, registry.resolved_code_root(record), args)
        if command == "status":
            if args.check and not inspect_instance(record, registry.resolved_code_root(record)).get("ready"):
                _status_output(registry, record, source, as_json=args.json)
                return EXIT_NOT_READY
            return _status_output(
                registry, record, source, as_json=args.json
            )
        if command == "stop":
            return stop_instance(registry, record, timeout=args.timeout)
        if command in {"update", "deploy"}:
            from tools.release_update import ReleaseUpdateError, run_source_release

            if args.confirm != record["name"]:
                raise InstanceRegistryError(
                    "Release confirmation must exactly match selected instance "
                    f"{record['name']!r}."
                )
            if record.get("managed") or record.get("source_kind") != "git":
                raise InstanceRegistryError(
                    "Source update is available only for a registered Git "
                    "source instance; packaged installs require a verified package."
                )
            root = registry.resolved_code_root(record)
            if args.stage_only:
                selected_id, selected_port, _gateway = configured_identity(
                    root, Path(record["bridge_home"])
                )
                if selected_id.upper() != str(record["instance_id"]).upper():
                    raise InstanceRegistryError("Selected instance configuration does not match the registry.")
                snapshot = {"instance_id": selected_id, "api_port": selected_port}
            else:
                snapshot = inspect_instance(record, root)
                if not (
                    snapshot.get("running")
                    and snapshot.get("healthy")
                    and snapshot.get("ready")
                    and snapshot.get("activity_verified")
                ):
                    print(
                        "HASHI: selected instance is not ready enough for a verified "
                        "release; no source was changed.",
                        file=sys.stderr,
                    )
                    return EXIT_NOT_READY
                if snapshot.get("busy"):
                    print(
                        "HASHI: selected instance is busy; no source was changed.",
                        file=sys.stderr,
                    )
                    return EXIT_BUSY
            try:
                result = run_source_release(
                    code_root=root,
                    bridge_home=Path(record["bridge_home"]),
                    instance_id=snapshot["instance_id"],
                    api_port=snapshot["api_port"],
                    runtime_command=_select_runtime(root, full=True),
                    remote=args.remote,
                    branch=args.branch,
                    timeout=args.timeout,
                    stage_only=args.stage_only,
                    trigger=getattr(args, "trigger", None) or ("cli:" + str(command)),
                )
            except ReleaseUpdateError as exc:
                _emit(exc.to_payload(), as_json=args.json)
                return EXIT_RUNTIME
            record_effect("source_prepared" if args.stage_only else "source_release_completed")
            _emit(result, as_json=args.json)
            return 0
        if command == "onboard":
            if record.get("managed") and record.get(
                "adopted_program_version"
            ) != registry.program_version:
                raise InstanceRegistryError(
                    f"Instance {record['name']} must explicitly adopt program "
                    f"{registry.program_version} before onboarding."
                )
            root = registry.resolved_code_root(record)
            configured = json.loads(_config_path(record, root).read_text(encoding="utf-8-sig")) if _config_path(record, root).exists() else {}
            if not any(a.get("name") == "hashiko" for a in configured.get("agents", [])):
                result = run_onboarding(record, root)
                if result:
                    return result
            os.environ["HASHI_TUI_INITIAL_AGENT"] = "hashiko"
            return _run_tui(registry, record)
        if command == "start":
            return start_instance(registry, record, timeout=args.timeout)
        if command == "tui" and not getattr(args, "attach_only", False) and not _is_provisioned(record, registry.resolved_code_root(record)):
            if args.non_interactive or not has_interactive_input():
                raise TerminalUsageError("ONBOARDING_REQUIRED: Run interactive hashi onboard")
            connected = run_onboarding(record, registry.resolved_code_root(record))
            if connected:
                return connected
        if command == "tui":
            return _run_tui(registry, record, attach_only=getattr(args, "attach_only", False))
        if command == "ui":
            return _run_external_ui(registry, record)
        parser.error(f"unsupported command: {command}")
    except (InstanceRegistryError, InstanceSelectionError) as exc:
        print(f"HASHI: {exc}", file=sys.stderr)
        return EXIT_USAGE
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    from scripts.terminal_support import invoke
    return invoke(_main, list(argv) if argv is not None else sys.argv[1:], TerminalUsageError)


if __name__ == "__main__":
    raise SystemExit(main())
# HASHI-Fingerprint: hfp_8736b9e12fd34b738438f5b705e71671
