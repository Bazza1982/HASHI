"""The cold-start preflight must not import a module from outside the generation.

Review finding this file answers: ``orchestrator/deploy_cold_start.py`` did
``from scripts.hashi_instance_cli import _select_core_runtime``.  Inside an
isolated Functions generation every ``scripts.*`` module is refused with
"project module is outside the qualified generation", so ``/hashideploy``
(plain and ``force``) died right after its progress line.

Each probe runs in its own interpreter: the generation boundary is enforced by
a meta-path finder, and installing one (or reloading modules to prove the
point) inside the pytest process would hand later tests a different module
object than the one the product imported.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_PROBE = r'''
import importlib
import importlib.abc
import sys
from pathlib import Path

root, tree, data, what = (Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])


class Refuse(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "scripts" or fullname.startswith("scripts."):
            raise ImportError(
                f"project module is outside the qualified generation: {fullname}"
            )
        return None


sys.path.insert(0, str(root))
sys.meta_path.insert(0, Refuse())

if what == "resolve":
    module = importlib.import_module("orchestrator.deploy_cold_start")
    try:
        module._resolve(tree, data_root=data, resolver=None)
    except BaseException as exc:  # noqa: BLE001 - the probe reports everything
        print("RESULT", type(exc).__name__, getattr(exc, "code", "") or "-", str(exc).replace("\n", " ")[:200])
    else:
        print("RESULT", "ok", "-", "")
else:
    module = importlib.import_module("orchestrator.commands.hashideploy")
    print("RESULT", "imported", module.run_staged_source_release.__module__, module.hashideploy_command.__module__)
'''


def _probe(tmp_path: Path, what: str) -> list[str]:
    data_root = tmp_path / "data"
    data_root.mkdir(exist_ok=True)
    tree = tmp_path / "tree"
    (tree / "scripts").mkdir(parents=True, exist_ok=True)
    import os

    env = dict(os.environ)
    env["HASHI_DATA_ROOT"] = str(data_root)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    completed = subprocess.run(
        [sys.executable, "-B", "-c", _PROBE, str(ROOT), str(tree), str(data_root), what],
        capture_output=True,
        text=True,
        timeout=180,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    lines = [line for line in completed.stdout.splitlines() if line.startswith("RESULT ")]
    assert lines, completed.stdout
    return lines[-1].split(" ", 3)[1:]


def test_the_preflight_resolves_without_the_scripts_tree(tmp_path):
    kind, code, message = _probe(tmp_path, "resolve")

    # The registry genuinely has no runtime for this tree, so the gate stops -
    # but it stops on the registry, never on the module boundary.
    assert kind == "ColdStartBlocked", (kind, code, message)
    assert code == "cold_start_runtime_unregistered", (kind, code, message)
    assert "qualified generation" not in message, message


def test_the_deploy_command_module_imports_inside_the_boundary(tmp_path):
    kind, runner, callback = _probe(tmp_path, "import")

    assert kind == "imported", (kind, runner, callback)
    assert runner == "tools.release_update", runner
    assert callback == "orchestrator.commands.hashideploy", callback
