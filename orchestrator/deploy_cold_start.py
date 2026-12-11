"""Cold-start preflight gate for source deployments (incident 2026-12-12).

The 2026-12-12 outage ran on a hot-update acceptance that never rebooted: the
production source moved to 6.0.0b1 while no Core/Functions runtime was
registered for that version, so the login task's launcher exited 78 at boot.

This module answers one question *before* the checkout moves: would the login
task's own resolution find a registered, qualified interpreter pair for the
candidate commit?  It runs the launcher's resolver
(``scripts.hashi_instance_cli._select_core_runtime``, the same call
``scripts/resolve_launch_runtime.py`` makes for the login task) against a
throwaway worktree of the candidate commit, with the same registry
(``HASHI_DATA_ROOT`` / ``default_data_root()``) that task reads.  No second
parser, no reimplementation of the version or lock rules.
"""
from __future__ import annotations

from pathlib import Path
import getpass
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from typing import Any, Callable

PRODUCTION_EXIT_RUNTIME = 78
GATE_KIND = "cold_start_preflight"

_BLOCKED = {
    "cold_start_commit_missing": "the candidate commit could not be resolved in the source checkout",
    "cold_start_worktree_failed": "a throwaway worktree of the candidate commit could not be created",
    "cold_start_version_missing": "the candidate source declares no version",
    "cold_start_runtime_unregistered": "no registered Core/Functions runtime answers for the candidate source version",
    "cold_start_interpreter_missing": "the resolved interpreter path does not exist",
    "cold_start_selection_invalid": "the launcher resolver returned no usable interpreter command",
}


class ColdStartBlocked(RuntimeError):
    """The candidate commit cannot cold start; the deployment must stop here."""

    def __init__(self, code: str, message: str, *, details: Any = None):
        super().__init__(message)
        self.code = code if code in _BLOCKED else "cold_start_selection_invalid"
        self.message = message
        self.details = details

    def to_payload(self) -> dict[str, Any]:
        return {
            "error": "deploy_cold_start_blocked",
            "phase": GATE_KIND,
            "code": self.code,
            "message": self.message,
            "hint": _BLOCKED[self.code],
            "details": self.details,
            "production_exit_code": PRODUCTION_EXIT_RUNTIME,
            "note": "production source and running processes were left untouched",
        }


def _git(code_root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(code_root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )


def candidate_commit(code_root: Path, commit: str) -> str:
    """Resolve the candidate the way git will; a missing commit blocks the deploy."""
    result = _git(Path(code_root), "rev-parse", "--verify", commit + "^{commit}")
    if result.returncode != 0 or not result.stdout.strip():
        raise ColdStartBlocked(
            "cold_start_commit_missing",
            str(commit) + " is not a commit in " + str(code_root),
            details=(result.stderr or "").strip()[:700],
        )
    return result.stdout.strip()


def _candidate_version(tree: Path) -> str:
    metadata = tree / "pyproject.toml"
    try:
        values = tomllib.loads(metadata.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ColdStartBlocked(
            "cold_start_version_missing",
            str(metadata) + " is unreadable",
            details=str(exc)[:700],
        ) from exc
    version = str(values.get("project", {}).get("version") or "").strip()
    if not version:
        raise ColdStartBlocked(
            "cold_start_version_missing",
            str(metadata) + " declares no project.version",
        )
    return version


def _installation_id(runtime: Any) -> str:
    if isinstance(runtime, dict):
        for key in ("install_id", "installation_id", "id", "name", "path"):
            value = runtime.get(key)
            if value:
                return str(value)
    return str(runtime)[:200] if runtime is not None else ""


def cold_start_preflight(
    code_root: Path,
    commit: str,
    *,
    data_root: Path | None = None,
    resolver: Callable[..., Any] | None = None,
    keep_tree: bool = False,
) -> dict[str, Any]:
    """Resolve the candidate commit the way the login task would, without switching.

    ``resolver`` exists for tests; the default is the launcher's own resolver.
    """
    code_root = Path(code_root)
    resolved = candidate_commit(code_root, commit)
    holder = Path(tempfile.mkdtemp(prefix="hashi-coldstart-"))
    tree = holder / "candidate"
    added = False
    try:
        add = _git(code_root, "worktree", "add", "--detach", "--force", str(tree), resolved)
        if add.returncode != 0 or not (tree / "pyproject.toml").is_file():
            raise ColdStartBlocked(
                "cold_start_worktree_failed",
                "could not materialise the candidate commit outside production",
                details=(add.stderr or "").strip()[:700],
            )
        added = True
        version = _candidate_version(tree)
        command, runtime = _resolve(tree, data_root=data_root, resolver=resolver)
        interpreter = Path(command[0])
        if not interpreter.is_file():
            raise ColdStartBlocked(
                "cold_start_interpreter_missing",
                "the login-task resolver chose " + str(interpreter) + ", which does not exist",
                details={"version": version, "commit": resolved, "interpreter": str(interpreter)},
            )
        evidence = _evidence(resolved, version, (command, runtime), interpreter)
        if keep_tree:
            evidence["worktree"] = str(tree)
        return evidence
    finally:
        if added:
            _git(code_root, "worktree", "remove", "--force", str(tree))
        if not keep_tree:
            shutil.rmtree(holder, ignore_errors=True)


def _resolve(tree: Path, *, data_root: Path | None, resolver: Callable[..., Any] | None):
    root = Path(__file__).resolve().parents[1]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from tools.instance_registry import InstanceRegistryError

    previous = os.environ.get("HASHI_DATA_ROOT")
    if data_root is not None:
        os.environ["HASHI_DATA_ROOT"] = str(data_root)
    try:
        chooser = resolver
        if chooser is None:
            from scripts.hashi_instance_cli import _select_core_runtime

            chooser = _select_core_runtime
        try:
            selected = chooser(tree, with_functions=True)
        except InstanceRegistryError as exc:
            raise ColdStartBlocked(
                "cold_start_runtime_unregistered",
                "no registered runtime answers for " + str(tree),
                details=str(exc)[:700],
            ) from exc
    finally:
        if data_root is not None:
            if previous is None:
                os.environ.pop("HASHI_DATA_ROOT", None)
            else:
                os.environ["HASHI_DATA_ROOT"] = previous
    command, runtime = selected if isinstance(selected, tuple) else (selected, None)
    if isinstance(command, (str, Path)):
        command = [str(command)]
    if not isinstance(command, (list, tuple)) or not command or not str(command[0]).strip():
        raise ColdStartBlocked(
            "cold_start_selection_invalid",
            "the launcher resolver returned no interpreter command",
            details=json.dumps(command, ensure_ascii=False, default=str)[:700],
        )
    return [str(part) for part in command], runtime


def _evidence(commit: str, version: str, selection: Any, interpreter: Path) -> dict[str, Any]:
    command, runtime = selection
    return {
        "kind": GATE_KIND,
        "ok": True,
        "commit": commit,
        "version": version,
        "core_python": str(interpreter),
        "core_installation": str(interpreter.parent),
        "functions_installation": _installation_id(runtime),
        "selection": command,
        "actor": str(os.environ.get("HASHI_DEPLOY_ACTOR") or "").strip() or getpass.getuser(),
        "trigger": "cli:deploy",
        "note": "resolved with the login task's own resolver; no source was switched",
    }


def require_cold_start_preflight(code_root: Path, commit: str, **kwargs: Any) -> dict[str, Any]:
    """Gate a deployment: return receipt evidence, or raise ColdStartBlocked."""
    return cold_start_preflight(code_root, commit, **kwargs)
