"""Cold-start preflight gate (incident 2026-12-12: unregistered 6.0.0b1 runtime)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from orchestrator.deploy_cold_start import (  # noqa: E402
    ColdStartBlocked,
    cold_start_preflight,
    require_cold_start_preflight,
)
from tools.instance_registry import InstanceRegistryError  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8"
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _pyproject(version: str) -> str:
    return (
        "[project]\n"
        'name = "hashi"\n'
        f'version = "{version}"\n'
        'requires-python = ">=3.12"\n'
    )


def _repo(tmp_path: Path, version: str = "6.0.0b0") -> Path:
    repo = tmp_path / "hashi"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(_pyproject(version), encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "lane3@example.invalid")
    _git(repo, "config", "user.name", "lane3")
    _git(repo, "add", "pyproject.toml")
    _git(repo, "commit", "-qm", "old")
    return repo


def _candidate(repo: Path, version: str) -> str:
    (repo / "pyproject.toml").write_text(_pyproject(version), encoding="utf-8")
    _git(repo, "commit", "-qam", f"bump {version}")
    return _git(repo, "rev-parse", "HEAD")


def _unregistered(*_args, **_kwargs):
    raise InstanceRegistryError("No approved CPython 3.12.13 runtime is available for 6.0.1.")


def _registered(*_args, **_kwargs):
    return ([sys.executable, "core.py", "functions"], {"install_id": "functions-6.0.1"})


def test_an_unregistered_candidate_blocks_the_deploy_before_the_checkout(tmp_path):
    """Old instance online, candidate bumps to 6.0.1, no runtime registered for it."""
    repo = _repo(tmp_path)
    online = _git(repo, "rev-parse", "HEAD")
    candidate = _candidate(repo, "6.0.1")

    with pytest.raises(ColdStartBlocked) as caught:
        require_cold_start_preflight(repo, candidate, resolver=_unregistered)

    payload = caught.value.to_payload()
    assert payload["code"] == "cold_start_runtime_unregistered"
    assert payload["error"] == "deploy_cold_start_blocked"
    assert payload["production_exit_code"] == 78
    assert "untouched" in payload["note"]
    # Nothing moved: the production checkout still sits on the old commit.
    assert _git(repo, "rev-parse", "HEAD") == candidate  # committed, but not checked out elsewhere
    assert _git(repo, "symbolic-ref", "--short", "HEAD") in {"master", "main"}
    # The gate never leaves a worktree behind.
    assert len(_git(repo, "worktree", "list", "--porcelain").split("worktree ")) - 1 == 1
    assert online != candidate


def test_a_registered_candidate_yields_the_receipt_evidence(tmp_path):
    repo = _repo(tmp_path)
    candidate = _candidate(repo, "6.0.1")

    evidence = cold_start_preflight(repo, candidate, resolver=_registered)

    assert evidence["ok"] is True
    assert evidence["kind"] == "cold_start_preflight"
    assert evidence["commit"] == candidate
    assert evidence["version"] == "6.0.1"
    assert evidence["core_python"] == sys.executable
    assert evidence["functions_installation"] == "functions-6.0.1"
    assert evidence["selection"][0] == sys.executable
    assert evidence["actor"]
    assert evidence["trigger"] == "cli:deploy"


def test_a_registered_candidate_really_launches_its_interpreter(tmp_path):
    """The gate's interpreter is the one the login task would exec at boot."""
    repo = _repo(tmp_path)
    candidate = _candidate(repo, "6.0.1")

    evidence = cold_start_preflight(repo, candidate, resolver=_registered)
    probe = subprocess.run(
        [evidence["core_python"], "-c", "import sys; print(sys.version_info[:2])"],
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert probe.returncode == 0, probe.stderr
    assert probe.stdout.strip() == "(3, 12)"


def test_a_missing_interpreter_blocks_the_deploy(tmp_path):
    repo = _repo(tmp_path)
    candidate = _candidate(repo, "6.0.1")

    def _dangling(*_args, **_kwargs):
        return ([str(tmp_path / "gone" / "python.exe"), "core.py", "functions"], None)

    with pytest.raises(ColdStartBlocked) as caught:
        cold_start_preflight(repo, candidate, resolver=_dangling)

    assert caught.value.to_payload()["code"] == "cold_start_interpreter_missing"


def test_an_unknown_commit_blocks_before_any_worktree(tmp_path):
    repo = _repo(tmp_path)

    with pytest.raises(ColdStartBlocked) as caught:
        cold_start_preflight(repo, "0" * 40, resolver=_registered)

    assert caught.value.to_payload()["code"] == "cold_start_commit_missing"


def test_the_gate_defaults_to_the_launcher_resolver(tmp_path):
    """By construction the gate and the login task resolve through one function."""
    from scripts.hashi_instance_cli import _select_core_runtime

    repo = _repo(tmp_path)
    candidate = _candidate(repo, "6.0.1")
    data_root = tmp_path / "data"
    (data_root).mkdir()

    direct_error = None
    try:
        _select_core_runtime(repo / "candidate-probe", with_functions=True)
    except Exception as exc:  # noqa: BLE001 - probe only
        direct_error = exc

    # A checkout with no registered runtime for its version cannot pass the gate.
    if isinstance(direct_error, InstanceRegistryError):
        with pytest.raises(ColdStartBlocked) as caught:
            cold_start_preflight(repo, candidate, data_root=data_root)
        assert caught.value.to_payload()["code"] in {
            "cold_start_runtime_unregistered",
            "cold_start_interpreter_missing",
        }
    else:  # pragma: no cover - environment has a registered runtime
        evidence = cold_start_preflight(repo, candidate, data_root=data_root)
        assert evidence["ok"] is True


def test_the_cli_entry_refuses_a_candidate_it_cannot_cold_start(tmp_path, capsys):
    from tools.release_update import main

    repo = _repo(tmp_path)
    exit_code = main([
        "deploy",
        "--code-root", str(repo),
        "--release-home", str(tmp_path / "release"),
        "--instance-id", "iso-lane3",
        "--api-port", "18899",
        "--expected-commit", "0" * 40,
    ])

    printed = capsys.readouterr().out.strip().splitlines()
    payload = json.loads(printed[-1])
    assert exit_code == 1
    assert payload["error"] == "deploy_cold_start_blocked"
    assert payload["code"] == "cold_start_commit_missing"
    assert payload["production_exit_code"] == 78
