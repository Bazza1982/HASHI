"""Round 2 of PR #408: the gate must run before the checkout moves.

Review findings this file answers:

* P1 - ``run_staged_source_release`` (auto-update, /hashideploy, ``stage``) and
  ``run_source_release`` (``deploy``) moved the checkout *before* the gate ran, so
  a refusal contradicted its own "production source left untouched" receipt.
* P1 - the gate resolved runtimes in whatever ``HASHI_DATA_ROOT`` the calling
  process had, not in the directory the login task passes as
  ``-RuntimeDataRoot``.
* P2 - the staged receipt carried no cold-start evidence at all.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from orchestrator.deploy_cold_start import ColdStartBlocked, cold_start_preflight  # noqa: E402
from tools.release_update import ReleaseUpdateError  # noqa: E402
from tools.instance_registry import InstanceRegistryError  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8"
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip()


def _pyproject(version: str) -> str:
    return (
        "[project]\n"
        'name = "hashi"\n'
        f'version = "{version}"\n'
        'requires-python = ">=3.12"\n'
    )


def _deployed_repo(tmp_path: Path) -> tuple[Path, str, str]:
    """A checkout sitting on the deployed commit with the candidate on origin."""
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-q")
    work = tmp_path / "hashi"
    work.mkdir()
    (work / "pyproject.toml").write_text(_pyproject("6.0.0b0"), encoding="utf-8")
    _git(work, "init", "-q")
    _git(work, "config", "user.email", "lane3@example.invalid")
    _git(work, "config", "user.name", "lane3")
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "deployed 6.0.0b0")
    _git(work, "branch", "-M", "main")
    _git(work, "remote", "add", "origin", str(bare))
    _git(work, "push", "-q", "origin", "main")
    deployed = _git(work, "rev-parse", "HEAD")
    (work / "pyproject.toml").write_text(_pyproject("6.0.0b1"), encoding="utf-8")
    _git(work, "commit", "-qam", "candidate 6.0.0b1")
    candidate = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", "origin", "main")
    _git(work, "reset", "--hard", deployed)
    return work, deployed, candidate


@pytest.fixture()
def isolated_root(tmp_path, monkeypatch):
    """An empty installation catalogue; the boot task's own root is unknown."""
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("HASHI_DATA_ROOT", str(data))
    monkeypatch.setattr(
        "orchestrator.deploy_cold_start.login_task_runtime_data_root",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "orchestrator.deploy_cold_start.login_task_definition",
        lambda *args, **kwargs: {},
    )
    return data


def _witness_gate(monkeypatch, repo: Path) -> list[str]:
    """Record the checkout's HEAD at the moment the gate actually runs."""
    from tools import release_update

    real = release_update.require_cold_start_preflight
    seen: list[str] = []

    def witness(commit, *args, **kwargs):
        seen.append(_git(repo, "rev-parse", "HEAD"))
        return real(commit, *args, **kwargs)

    monkeypatch.setattr(release_update, "require_cold_start_preflight", witness)
    return seen


def test_the_staged_entry_refuses_before_the_checkout_moves(
    tmp_path, isolated_root, monkeypatch
):
    from tools.release_update import run_staged_source_release

    work, deployed, candidate = _deployed_repo(tmp_path)
    assert candidate != deployed
    seen = _witness_gate(monkeypatch, work)

    with pytest.raises(ReleaseUpdateError) as caught:
        run_staged_source_release(
            code_root=work,
            bridge_home=tmp_path / "home",
            instance_id="lane3-test",
            runtime_command=[sys.executable],
        )

    assert caught.value.details["cause"]["cold_start"]["code"] == "cold_start_runtime_unregistered"
    # The gate saw the *deployed* commit, so it ran before the checkout moved.
    assert seen == [deployed]
    assert _git(work, "rev-parse", "HEAD") == deployed
    assert _git(work, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _git(work, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert _git(work, "stash", "list") == ""


def test_the_force_entry_refuses_before_the_checkout_moves(
    tmp_path, isolated_root, monkeypatch
):
    from tools.release_update import run_staged_source_release

    work, deployed, _candidate = _deployed_repo(tmp_path)
    seen = _witness_gate(monkeypatch, work)

    with pytest.raises(ReleaseUpdateError) as caught:
        run_staged_source_release(
            code_root=work,
            bridge_home=tmp_path / "home",
            instance_id="lane3-test",
            runtime_command=[sys.executable],
            force=True,
        )

    assert caught.value.details["cause"]["cold_start"]["code"] == "cold_start_runtime_unregistered"
    assert seen == [deployed]
    assert _git(work, "rev-parse", "HEAD") == deployed
    assert _git(work, "stash", "list") == ""


def _task_arguments(root: Path) -> str:
    return (
        "<Task><Actions><Exec><Command>cmd.exe</Command>"
        "<Arguments>/c \"\"%s\"\" -RuntimeDataRoot \"%s\"</Arguments>"
        "</Exec></Actions></Task>" % (r"C:\hashi\bin\bridge_ctl.ps1", root)
    )


def test_the_gate_reads_the_login_task_root_not_the_process_environment(tmp_path):
    repo, _deployed, candidate = _deployed_repo(tmp_path)
    login_root = tmp_path / "login-root"
    env_root = tmp_path / "env-root"
    login_root.mkdir()
    env_root.mkdir()
    seen: list[str] = []

    def registry_only_in_env(tree, **kwargs):
        current = str(os.environ.get("HASHI_DATA_ROOT") or "")
        seen.append(current)
        if Path(current) == env_root:
            return [sys.executable], {"install_id": "functions-live"}
        raise InstanceRegistryError("no runtime is registered for this version")

    # Registered only in the environment root while the boot task names the other
    # one: a gate that trusted the environment would pass the wrong deployment.
    os.environ["HASHI_DATA_ROOT"] = str(env_root)
    try:
        with pytest.raises(ColdStartBlocked) as caught:
            cold_start_preflight(
                repo, candidate, resolver=registry_only_in_env,
                instance_id="lane3-test",
                task_query=lambda name: _task_arguments(login_root),
            )
        assert caught.value.to_payload()["code"] == "cold_start_runtime_unregistered"
        assert seen and Path(seen[0]) == login_root
    finally:
        os.environ.pop("HASHI_DATA_ROOT", None)

    # Mirror image: registered in the boot task's root, absent from the
    # environment.  A gate that trusted the environment would block a good
    # deployment.
    os.environ["HASHI_DATA_ROOT"] = str(login_root)
    try:
        evidence = cold_start_preflight(
            repo, candidate, resolver=registry_only_in_env,
            instance_id="lane3-test",
            task_query=lambda name: _task_arguments(env_root),
        )
    finally:
        os.environ.pop("HASHI_DATA_ROOT", None)

    assert evidence["ok"] is True
    assert Path(evidence["runtime_data_root"]) == env_root
    assert evidence["runtime_data_root_source"] == "login_task"
    assert evidence["runtime_data_root_conflict"] is True
    assert evidence["commit"] == candidate
    assert evidence["version"] == "6.0.0b1"
    assert evidence["functions"]["installation"] == "functions-live"
    assert evidence["core"]["installation"]
    assert evidence["online_health"] == {"checked": False}


def test_the_staged_receipt_records_the_cold_start_evidence(tmp_path, monkeypatch):
    from tools import release_update

    repo, _deployed, candidate = _deployed_repo(tmp_path)
    home = tmp_path / "home"
    evidence = {
        "kind": "cold_start_preflight",
        "ok": True,
        "commit": candidate,
        "version": "6.0.0b1",
        "core": {"python": "C:/py/python.exe", "installation": "core-6.0.0b1"},
        "functions": {"installation": "functions-6.0.0b1", "command": ["python.exe"]},
        "trigger": "auto:staged",
        "actor": "operator",
        "runtime_data_root": str(tmp_path / "data"),
        "runtime_data_root_source": "login_task",
        "online_health": {"checked": True, "ok": True},
    }
    monkeypatch.setattr(release_update, "_require_clean_checkout", lambda *a, **k: candidate)
    monkeypatch.setattr(
        release_update, "_qualify_staged_functions",
        lambda root, home_, staging: {"source_commit": candidate},
    )

    result = release_update.prepare_staged_release(
        code_root=repo, bridge_home=home, instance_id="lane3-test",
        expected_commit=candidate, cold_start_preflight=evidence,
    )

    assert result["cold_start_preflight"] == evidence
    receipt = json.loads(Path(result["receipt_path"]).read_text(encoding="utf-8"))
    assert receipt["cold_start_preflight"]["trigger"] == "auto:staged"
    assert receipt["cold_start_preflight"]["commit"] == candidate
    assert receipt["cold_start_preflight"]["version"] == "6.0.0b1"
    assert receipt["cold_start_preflight"]["functions"]["installation"] == "functions-6.0.0b1"
    assert receipt["cold_start_preflight"]["core"]["installation"] == "core-6.0.0b1"
    # Online health stays a separate record: a 200 never stands in for the gate.
    assert receipt["cold_start_preflight"]["online_health"] == {"checked": True, "ok": True}
    assert result["running_verified"] is False


def test_the_login_launcher_exits_78_when_the_gate_would_refuse(tmp_path):
    """The failure the gate prevents, reproduced with the real launcher code."""
    tree = tmp_path / "candidate"
    _git(ROOT, "worktree", "add", "--detach", "--force", str(tree), "HEAD")
    try:
        empty = tmp_path / "empty-root"
        empty.mkdir()
        environment = dict(os.environ)
        environment["HASHI_DATA_ROOT"] = str(empty)
        environment["PYTHONPATH"] = str(tree)
        completed = subprocess.run(
            [sys.executable, str(tree / "scripts" / "resolve_launch_runtime.py"),
             "--code-root", str(tree), "--field", "core-executable"],
            capture_output=True, text=True, encoding="utf-8", env=environment, cwd=str(tree),
        )
        assert completed.returncode == 78, (completed.stdout, completed.stderr)
        assert "incomplete" in (completed.stderr or "").lower()
    finally:
        subprocess.run(
            ["git", "-C", str(ROOT), "worktree", "remove", "--force", str(tree)],
            capture_output=True, text=True,
        )


def test_the_deploy_entry_gates_before_the_checkout_moves(tmp_path, isolated_root, monkeypatch):
    """The full deployment used to die with NameError before it ever gated."""
    from tools import release_update

    work, deployed, candidate = _deployed_repo(tmp_path)
    assert candidate != deployed
    seen: list[str] = []

    def refuse(commit, *args, **kwargs):
        seen.append(_git(work, "rev-parse", "HEAD"))
        from orchestrator.deploy_cold_start import ColdStartBlocked as Blocked

        raise Blocked("cold_start_runtime_unregistered", "no registered pair")

    monkeypatch.setattr(release_update, "require_cold_start_preflight", refuse)
    class _Adapter:
        def __init__(self, *args, **kwargs):
            pass

        def preflight(self):
            return None

    monkeypatch.setattr(release_update, "LocalReleaseAdapter", _Adapter)

    with pytest.raises(ReleaseUpdateError) as caught:
        release_update.run_source_release(
            code_root=work,
            bridge_home=tmp_path / "home",
            instance_id="lane3-test",
            api_port=1,
            runtime_command=[sys.executable],
        )

    assert caught.value.phase == "cold_start_runtime_unregistered"
    details = caught.value.details
    block = details.get("cold_start") or details["cause"]["cold_start"]
    assert block["code"] == "cold_start_runtime_unregistered"
    assert seen == [deployed]
    assert _git(work, "rev-parse", "HEAD") == deployed
    assert _git(work, "worktree", "list", "--porcelain").count("worktree ") == 1


def _task_without_a_root() -> str:
    """The installer's normal task: an identity, no -RuntimeDataRoot."""
    return (
        "<Task><Actions><Exec><Command>cmd.exe</Command>"
        "<Arguments>/c \"\"%s\"\" -InstanceId lane3-test</Arguments>"
        "</Exec></Actions></Task>" % (r"C:\hashi\bin\bridge_ctl.ps1",)
    )


def test_a_root_the_deployment_chose_never_passes_the_gate(tmp_path, monkeypatch):
    """P1: the caller's temporary root is not the account's, so it cannot pass."""
    from orchestrator import deploy_cold_start as dcs

    repo_root, _deployed, candidate = _deployed_repo(tmp_path)
    caller_root = tmp_path / "caller-root"
    caller_root.mkdir()
    profile_root = tmp_path / "profile-root"
    profile_root.mkdir()
    seen: list[str] = []

    def resolver_only_in_the_caller(tree, **kwargs):
        # The gate hands the resolved root to the launcher through the
        # environment, and that is what the launcher reads.
        current = str(os.environ.get("HASHI_DATA_ROOT") or "")
        seen.append(current)
        if Path(current) == caller_root:
            return [sys.executable], {"install_id": "functions-live"}
        raise InstanceRegistryError("no runtime is registered for this version")

    monkeypatch.setenv("HASHI_DATA_ROOT", str(caller_root))
    monkeypatch.setattr(dcs, "profile_default_root", lambda: profile_root)

    with pytest.raises(ColdStartBlocked) as caught:
        cold_start_preflight(
            repo_root, candidate,
            resolver=resolver_only_in_the_caller,
            instance_id="lane3-test",
            task_query=lambda name: _task_without_a_root(),
            user_environment=lambda: None,
        )

    assert caught.value.to_payload()["code"] == "cold_start_runtime_unregistered"
    # The gate looked in the account's root, never in the caller's directory.
    assert seen and Path(seen[0]) == profile_root


def test_the_coordinator_hands_its_gate_to_the_subcommand(tmp_path, monkeypatch):
    """P1: one gate per deployment, locked before the source moved."""
    from tools import release_update

    work, _deployed, candidate = _deployed_repo(tmp_path)
    receipt = {
        "kind": release_update.GATE_KIND,
        "ok": True,
        "commit": candidate,
        "instance": "lane3-test",
        "trigger": "auto:staged",
        "runtime_data_root": "",
    }
    captured: list[list[str]] = []

    monkeypatch.setattr(
        release_update, "_cold_start_gate",
        lambda root, commit, *, instance_id, trigger: dict(receipt),
    )
    monkeypatch.setattr(
        release_update, "_verify_release_source", lambda *args, **kwargs: None,
    )

    real_run = release_update._run

    def fake_run(argv, **kwargs):
        parts = [str(part) for part in argv]
        if "tools.release_update" in parts and "stage" in parts:
            captured.append(parts)
            staged = json.dumps({
                "ok": True,
                "state": "ready_to_reboot",
                "target_commit": candidate,
                "instance_id": "lane3-test",
                "restarts_performed": False,
                "running_verified": False,
            })
            return subprocess.CompletedProcess(argv, 0, staged, "")
        # Git and the protected-core check still have to run for real.
        return real_run(argv, **kwargs)

    monkeypatch.setattr(release_update, "_run", fake_run)

    result = release_update.run_staged_source_release(
        code_root=work,
        bridge_home=tmp_path / "home",
        instance_id="lane3-test",
        runtime_command=[sys.executable],
        trigger="auto:staged",
    )

    assert result["ok"] is True
    argv = captured[-1]
    assert argv[argv.index("--trigger") + 1] == "auto:staged"
    handed = json.loads(argv[argv.index("--cold-start-evidence") + 1])
    assert handed["commit"] == candidate
    assert handed["instance"] == "lane3-test"
    assert handed["trigger"] == "auto:staged"
