"""Launch-command selection moved out of the CLI script.

The Functions generation can only import project modules that belong to the
generation, and ``scripts`` is not one of them, so the helpers that pick a
qualified Core launcher live here where both the CLI and the orchestrator can
reach them.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from tools.instance_registry import InstanceRegistryError, default_data_root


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
