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
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from typing import Any, Callable

PRODUCTION_EXIT_RUNTIME = 78
GATE_KIND = "cold_start_preflight"
TASK_OVERRIDE_ENV = "HASHI_USER_RUNTIME_TASK"
DEFAULT_TRIGGER = "cli:deploy"

_BLOCKED = {
    "cold_start_commit_missing": "the candidate commit could not be resolved in the source checkout",
    "cold_start_worktree_failed": "a throwaway worktree of the candidate commit could not be created",
    "cold_start_version_missing": "the candidate source declares no version",
    "cold_start_runtime_unregistered": "no registered Core/Functions runtime answers for the candidate source version",
    "cold_start_interpreter_missing": "the resolved interpreter path does not exist",
    "cold_start_selection_invalid": "the launcher resolver returned no usable interpreter command",
    "cold_start_runtime_root_unknown": (
        "the login task runs as another account and passes no -RuntimeDataRoot, so"
        " the directory it resolves runtimes in cannot be proven from here"
    ),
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
        return str(runtime)[:200]
    if isinstance(runtime, (list, tuple)):
        # The launcher hands back the Functions command itself, not a record.
        # Keep the command verbatim in the evidence and derive a stable id from
        # it, so a receipt identifies the installation it actually qualified.
        parts = [str(part) for part in runtime if str(part).strip()]
        if not parts:
            return ""
        digest = hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()[:16]
        return "functions:" + digest
    return str(runtime)[:200] if runtime is not None else ""


_TASK_MISSING_MARKERS = (
    "cannot find the file",
    "cannot find the task",
    "the system cannot find",
    "does not exist",
    "找不到指定的文件",
    "系统找不到",
    "找不到该任务",
    "不存在",
)

_TASK_DENIED_MARKERS = (
    "access is denied",
    "access denied",
    "拒绝访问",
)


def _task_failure_message(completed: Any) -> str:
    """Every readable form of what ``schtasks`` wrote about a failed query."""
    parts: list[str] = []
    for stream in (
        getattr(completed, "stderr", b""),
        getattr(completed, "stdout", b""),
    ):
        raw = stream or b""
        if not raw:
            continue
        for encoding in ("mbcs", "utf-8", "utf-16"):
            try:
                decoded = raw.decode(encoding)
            except (UnicodeDecodeError, LookupError):
                continue
            if decoded.strip():
                parts.append(decoded)
    return " ".join(parts)


def _classify_task_query(completed: Any) -> str:
    """``ok``, ``missing``, ``denied`` or ``unknown`` for one task query.

    "The installer never registered this name here" is not the same fact as
    "the task exists and this process may not read it": the first has no task
    directory to prove, while the second must stay fail-closed.
    """
    if getattr(completed, "returncode", 1) == 0:
        return "ok"
    message = _task_failure_message(completed).casefold()
    if any(marker.casefold() in message for marker in _TASK_DENIED_MARKERS):
        return "denied"
    if any(marker.casefold() in message for marker in _TASK_MISSING_MARKERS):
        return "missing"
    return "unknown"


def _scheduled_task_probe(task_name: str) -> tuple[str, str]:
    """Query one scheduled task, telling 'no such task' from 'not readable'."""
    try:
        completed = subprocess.run(
            ["schtasks", "/query", "/tn", task_name, "/xml"],
            capture_output=True,
        )
    except OSError:
        return "", "unknown"
    status = _classify_task_query(completed)
    if status != "ok":
        return "", status
    raw = completed.stdout or b""
    for encoding in ("utf-16", "utf-8", "mbcs"):
        try:
            return raw.decode(encoding), "ok"
        except (UnicodeDecodeError, LookupError):
            continue
    return "", "unknown"


def _scheduled_task_xml(task_name: str) -> str:
    """Read one scheduled task definition; an unreadable task is simply unknown."""
    return _scheduled_task_probe(task_name)[0]


def installer_task_name(instance_id: str | None = None) -> str:
    """The task name the native installer registers for this instance.

    ``packaging/windows/install-native-hashi-user-runtime.ps1`` defaults to
    ``"$InstanceId-User-Runtime"`` and lets the operator pass another name, so
    an override wins and the default stays exactly the installer's default.
    Prefixing the instance id again (``HASHI-<id>-User-Runtime``) queries a task
    that never exists, and the gate then falls back to whatever environment the
    caller happens to carry.
    """
    override = str(os.environ.get(TASK_OVERRIDE_ENV) or "").strip()
    if override:
        return override
    name = str(instance_id or "").strip()
    return (name + "-User-Runtime") if name else ""


def login_task_definition(
    instance_id: str | None = None,
    *,
    query: Callable[[str], str] | None = None,
    probe: Callable[[str], tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Read the boot task the installer registered; an absent one is empty."""
    name = installer_task_name(instance_id)
    if not name:
        return {}
    try:
        if probe is not None:
            xml, status = probe(name)
        elif query is not None:
            xml, status = str(query(name) or ""), "ok"
        else:
            xml, status = _scheduled_task_probe(name)
    except Exception:
        xml, status = "", "unknown"
    if not xml and status == "missing":
        # The installer never registered this name on this machine, so there is
        # no task directory that could be proven.  Falling back to the caller's
        # documented roots is honest; blocking the deployment is not.
        return {}
    if not xml:
        # The task exists -- the installer registered this name -- but its
        # definition could not be read: access denied, a failed query, empty
        # output.  Reporting that as "no task" made the gate fall back to this
        # process's own environment, which is exactly the guess it must not
        # make about the directory the logon task resolves runtimes in.
        return {"task_name": name, "task_xml": "", "unreadable": True}
    return {"task_name": name, "task_xml": xml}


def _task_argument(xml: str, flag: str) -> str:
    match = re.search(re.escape(flag) + r'\s+(?:"([^"]+)"|(\S+))', str(xml or ""))
    if match is None:
        return ""
    return (match.group(1) or match.group(2) or "").strip()


def _current_identity() -> str:
    name = str(os.environ.get("USERNAME") or "").strip()
    if name:
        return name
    try:
        return str(getpass.getuser() or "").strip()
    except Exception:
        return ""


def _same_identity(task_identity: str, current: str) -> bool:
    def tail(value: str) -> str:
        parts = [part for part in re.split(r"[\\/]+", str(value or "").strip()) if part]
        return parts[-1].casefold() if parts else ""
    left, right = tail(task_identity), tail(current)
    return bool(left) and left == right


def login_task_runtime_data_root(
    instance_id: str | None = None,
    *,
    query: Callable[[str], str] | None = None,
    probe: Callable[[str], tuple[str, str]] | None = None,
    definition: dict[str, Any] | None = None,
) -> Path | None:
    """Return the ``-RuntimeDataRoot`` the boot task passes to its launcher.

    The gate has to resolve runtimes in *that* directory.  A CLI run from an
    operator shell carries whatever ``HASHI_DATA_ROOT`` that shell has, which is
    not necessarily the one the login task uses; resolving against the wrong
    directory passes or blocks the wrong deployment.
    """
    task = definition if definition is not None else login_task_definition(
        instance_id, query=query, probe=probe,
    )
    value = _task_argument(str(task.get("task_xml") or ""), "-RuntimeDataRoot")
    return Path(value) if value else None


def _same_root(left: Path, right: Path) -> bool:
    try:
        return os.path.normcase(str(Path(left).resolve())) == os.path.normcase(
            str(Path(right).resolve())
        )
    except OSError:
        return os.path.normcase(str(left)) == os.path.normcase(str(right))


def persistent_user_data_root() -> str | None:
    """The account's persisted ``HASHI_DATA_ROOT``, or ``None``.

    A logon task inherits the environment of the account it runs as, so this --
    not the environment of whatever process happens to run a deployment -- is
    the value its launcher would see.  Only the current account's hive can be
    read, and that is exactly the account whose task this process may speak
    for; anything else is refused rather than guessed.
    """
    if sys.platform != "win32":
        return None
    try:
        import winreg
    except ImportError:  # pragma: no cover - Windows always ships winreg
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _kind = winreg.QueryValueEx(key, "HASHI_DATA_ROOT")
    except OSError:
        return None
    text = str(value or "").strip()
    return text or None


def profile_default_root() -> Path:
    """The default root a launcher picks when nothing overrides it.

    ``tools.instance_registry.default_data_root`` also honours
    ``HASHI_DATA_ROOT`` from the process, which is the directory a deployment
    sets for its own children; that is not the account's default, so the
    profile is resolved here without consulting it.
    """
    if sys.platform == "win32":
        local = str(os.environ.get("LOCALAPPDATA") or "").strip()
        base = Path(local) if local else Path.home() / "AppData" / "Local"
        return (base / "HASHI").resolve()
    xdg = str(os.environ.get("XDG_DATA_HOME") or "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return (base / "hashi").resolve()


def resolve_runtime_data_root(
    explicit: Path | None = None,
    instance_id: str | None = None,
    *,
    query: Callable[[str], str] | None = None,
    probe: Callable[[str], tuple[str, str]] | None = None,
    user_environment: Callable[[], str | None] | None = None,
) -> tuple[Path, str, bool]:
    """Pick the directory the boot task resolves runtimes in.

    Returns ``(root, source, conflict)``.  The login task's own configuration
    outranks this process's environment, and a disagreement is reported rather
    than silently resolved either way.
    """
    if explicit is not None:
        return Path(explicit), "argument", False
    from tools.instance_registry import default_data_root

    environment = str(os.environ.get("HASHI_DATA_ROOT") or "").strip()
    # A caller that injects a lookup is asking for the task path on any
    # platform; otherwise only Windows has a logon task to read.
    task = (
        login_task_definition(instance_id, query=query, probe=probe)
        if (query is not None or probe is not None or sys.platform == "win32")
        else {}
    )
    if task and task.get("unreadable"):
        raise ColdStartBlocked(
            "cold_start_runtime_root_unknown",
            "the login task " + str(task.get("task_name") or "")
            + " could not be read from this process, so the directory it"
            " resolves runtimes in cannot be proven",
            details={"task_name": task.get("task_name"), "readable": False},
        )
    task_root = login_task_runtime_data_root(instance_id, definition=task)
    if task_root is not None:
        conflict = bool(environment) and not _same_root(task_root, Path(environment))
        return task_root, "login_task", conflict
    if task:
        # The task exists but passes no -RuntimeDataRoot: its launcher falls back
        # to the default root of the account it runs as.  Reading this process's
        # environment would then resolve in a directory that may belong to a
        # different user, so an unprovable root is refused instead of guessed.
        identity = _task_argument(str(task.get("task_xml") or ""), "-ExpectedIdentity")
        if identity and not _same_identity(identity, _current_identity()):
            raise ColdStartBlocked(
                "cold_start_runtime_root_unknown",
                "the login task " + str(task.get("task_name") or "")
                + " runs as " + identity + " and passes no -RuntimeDataRoot, so the"
                " directory it resolves runtimes in cannot be proven from this process",
                details={"task_name": task.get("task_name"), "identity": identity},
            )
        # The task passes no -RuntimeDataRoot, so its launcher resolves the
        # root of the account it runs as.  This process's HASHI_DATA_ROOT is
        # a directory the caller chose -- a deployment hands its children a
        # temporary one -- so it is never treated as the task's: only the
        # account's persisted value counts, and the profile default when the
        # account sets none.  A disagreement is still reported.
        account_root = (user_environment or persistent_user_data_root)()
        if account_root:
            persisted = Path(account_root)
            conflict = bool(environment) and not _same_root(
                persisted, Path(environment),
            )
            return persisted, "login_task_user_environment", conflict
        profile_root = profile_default_root()
        conflict = bool(environment) and not _same_root(
            profile_root, Path(environment),
        )
        return profile_root, "login_task_profile_default", conflict
    if sys.platform != "win32" and query is None and environment:
        # No logon task exists to read here, so nothing can contradict the
        # caller.  On Windows an unreadable task is refused above instead.
        return Path(environment), "environment", False
    return default_data_root(), "default", False


def cold_start_preflight(
    code_root: Path,
    commit: str,
    *,
    data_root: Path | None = None,
    resolver: Callable[..., Any] | None = None,
    keep_tree: bool = False,
    instance_id: str | None = None,
    task_query: Callable[[str], str] | None = None,
    user_environment: Callable[[], str | None] | None = None,
    trigger: str = DEFAULT_TRIGGER,
    actor: str | None = None,
    online_health: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve the candidate commit the way the login task would, without switching.

    ``resolver`` exists for tests; the default is the launcher's own resolver.
    """
    code_root = Path(code_root)
    resolved = candidate_commit(code_root, commit)
    data_root, root_source, root_conflict = resolve_runtime_data_root(
        data_root, instance_id, query=task_query,
        user_environment=user_environment,
    )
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
        evidence = _evidence(
            resolved, version, (command, runtime), interpreter,
            trigger=trigger, actor=actor, data_root=data_root,
            instance_id=instance_id,
            root_source=root_source, root_conflict=root_conflict,
            online_health=online_health, functions=_functions_selection(runtime, tree),
        )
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


def _core_installation(interpreter: Path, runtime: Any) -> str:
    if isinstance(runtime, dict):
        core = runtime.get("core")
        if isinstance(core, dict):
            for key in ("install_id", "installation_id", "id", "path"):
                if core.get(key):
                    return str(core[key])
    return str(interpreter.parent)


def _functions_selection(runtime: Any, tree: Path) -> dict[str, Any]:
    """Ask the same checker for the Functions half of the qualified pair.

    The Core command cannot stand in for it: the receipt has to record what
    Functions would actually run.
    """
    checker = Path(tree) / "scripts" / "check_runtime_selection.py"
    prefix = [str(part) for part in (runtime or ()) if str(part).strip()]
    if not prefix or not checker.is_file():
        return {"error": "the functions probe is unavailable"}
    try:
        result = subprocess.run(
            [*prefix, "-I", "-B", str(checker), "--code-root", str(tree)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=180, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"error": f"{type(exc).__name__}: {exc}"[:300]}
    if result.returncode:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        return {"error": (detail[-1] if detail else "the functions probe failed")[:300]}
    try:
        payload = json.loads((result.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        return {"error": f"the functions probe returned no JSON: {exc}"[:300]}
    chosen = payload.get("functions") if isinstance(payload, dict) else None
    if not isinstance(chosen, dict):
        return {"error": "the functions probe returned no fingerprint"}
    return {
        "python": str(chosen.get("python") or chosen.get("executable") or ""),
        "installation": str(payload.get("FR_ID") or chosen.get("installation_digest") or ""),
        "role": str(chosen.get("role") or ""),
    }


def _evidence(
    commit: str,
    version: str,
    selection: Any,
    interpreter: Path,
    *,
    trigger: str = DEFAULT_TRIGGER,
    actor: str | None = None,
    data_root: Path | None = None,
    root_source: str = "",
    root_conflict: bool = False,
    instance_id: str | None = None,
    online_health: dict[str, Any] | None = None,
    functions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    command, runtime = selection
    core_installation = _core_installation(interpreter, runtime)
    functions_installation = _installation_id(runtime)
    picked = functions if isinstance(functions, dict) else {}
    functions_python = str(picked.get("python") or "")
    functions_role = str(picked.get("role") or "")
    functions_error = str(picked.get("error") or "")
    if picked.get("installation"):
        functions_installation = str(picked["installation"])
    resolved_actor = (
        str(actor or "").strip()
        or str(os.environ.get("HASHI_DEPLOY_ACTOR") or "").strip()
        or getpass.getuser()
    )
    return {
        "kind": GATE_KIND,
        "ok": True,
        "commit": commit,
        "instance": str(instance_id or ""),
        "version": version,
        "core": {
            "python": str(interpreter),
            "installation": core_installation,
            "command": [str(part) for part in command] if command else [],
        },
        "functions": {
            "python": functions_python,
            "installation": functions_installation,
            "command": [functions_python] if functions_python else [],
            "role": functions_role,
            "identity_error": functions_error,
        },
        "core_python": str(interpreter),
        "core_installation": core_installation,
        "functions_installation": functions_installation,
        "selection": command,
        "actor": resolved_actor,
        "trigger": str(trigger or DEFAULT_TRIGGER),
        "runtime_data_root": str(data_root) if data_root is not None else "",
        "runtime_data_root_source": str(root_source),
        "runtime_data_root_conflict": bool(root_conflict),
        "online_health": online_health if online_health is not None else {"checked": False},
        "note": "resolved with the login task's own resolver; no source was switched",
    }


def require_cold_start_preflight(code_root: Path, commit: str, **kwargs: Any) -> dict[str, Any]:
    """Gate a deployment: return receipt evidence, or raise ColdStartBlocked."""
    return cold_start_preflight(code_root, commit, **kwargs)
