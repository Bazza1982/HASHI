"""Round 3 of PR #408.

Review findings this file answers:

* P1 - the gate queried ``HASHI-<id>-User-Runtime`` while the native installer
  registers ``<id>-User-Runtime``, so it read no task and fell back to whatever
  environment the caller had.
* P1 - with no ``-RuntimeDataRoot`` in the task, the root belongs to the account
  the task runs as; reading this process's environment proved nothing.
* P2 - the receipt repeated Core's command for Functions and lost the real
  trigger.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from orchestrator.deploy_cold_start import (  # noqa: E402
    ColdStartBlocked,
    _evidence,
    _functions_selection,
    installer_task_name,
    resolve_runtime_data_root,
)

TASK_XML = """<Task><Actions><Exec><Command>{command}</Command><Arguments>{arguments}</Arguments></Exec>
</Actions></Task>"""


def _task(root: Path | None = None, identity: str | None = None) -> str:
    arguments = '-InstanceId HASHI4'
    if root is not None:
        arguments += ' -RuntimeDataRoot "%s"' % root
    if identity is not None:
        arguments += ' -ExpectedIdentity "%s"' % identity
    return TASK_XML.format(command=r"C:\hashi\bin\launcher.ps1", arguments=arguments)


def test_the_task_name_matches_what_the_installer_registers(monkeypatch):
    monkeypatch.delenv("HASHI_USER_RUNTIME_TASK", raising=False)
    # install-native-hashi-user-runtime.ps1: $TaskName = "$InstanceId-User-Runtime"
    assert installer_task_name("HASHI4") == "HASHI4-User-Runtime"
    assert not installer_task_name("HASHI4").startswith("HASHI-HASHI4")


def test_an_operator_configured_task_name_wins(monkeypatch):
    monkeypatch.setenv("HASHI_USER_RUNTIME_TASK", "Custom-Runtime")
    assert installer_task_name("HASHI4") == "Custom-Runtime"


def test_the_gate_queries_the_registered_task_name(monkeypatch):
    monkeypatch.delenv("HASHI_USER_RUNTIME_TASK", raising=False)
    monkeypatch.delenv("HASHI_DATA_ROOT", raising=False)
    asked: list[str] = []

    def query(name: str) -> str:
        asked.append(name)
        return _task(Path(r"C:\ProgramData\HASHI"))

    root, source, conflict = resolve_runtime_data_root(None, "HASHI4", query=query)

    assert asked == ["HASHI4-User-Runtime"]
    assert root == Path(r"C:\ProgramData\HASHI")
    assert source == "login_task"
    assert conflict is False


def test_an_explicit_task_root_outranks_the_caller_environment(tmp_path, monkeypatch):
    login_root = tmp_path / "login-root"
    env_root = tmp_path / "env-root"
    monkeypatch.setenv("HASHI_DATA_ROOT", str(env_root))

    root, source, conflict = resolve_runtime_data_root(
        None, "HASHI4", query=lambda name: _task(login_root),
    )

    assert root == login_root
    assert source == "login_task"
    assert conflict is True


def test_a_foreign_task_account_without_a_root_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("HASHI_DATA_ROOT", str(tmp_path / "env-root"))

    with pytest.raises(ColdStartBlocked) as caught:
        resolve_runtime_data_root(
            None, "HASHI4",
            query=lambda name: _task(None, identity=r"OTHERHOST\someone-else"),
        )

    assert caught.value.code == "cold_start_runtime_root_unknown"
    assert caught.value.details["task_name"] == "HASHI4-User-Runtime"


def test_the_deployment_process_environment_is_never_the_accounts_root(
    tmp_path, monkeypatch,
):
    """P1: a deployment's temporary HASHI_DATA_ROOT is not the account's root."""
    from orchestrator import deploy_cold_start as dcs

    caller_root = tmp_path / "caller-root"
    profile_root = tmp_path / "profile-root"
    monkeypatch.setenv("HASHI_DATA_ROOT", str(caller_root))
    monkeypatch.setenv("USERNAME", "barry")
    monkeypatch.setattr(dcs, "profile_default_root", lambda: profile_root)

    root, source, conflict = resolve_runtime_data_root(
        None, "HASHI4",
        query=lambda name: _task(None, identity=r"MACHINE\barry"),
        user_environment=lambda: None,
    )

    assert root == profile_root
    assert source == "login_task_profile_default"
    # The caller's root disagreed with the account's, and that is reported
    # rather than silently resolved either way.
    assert conflict is True


def test_the_accounts_persisted_root_outranks_the_deployment_environment(
    tmp_path, monkeypatch,
):
    caller_root = tmp_path / "caller-root"
    persisted = tmp_path / "persisted-root"
    monkeypatch.setenv("HASHI_DATA_ROOT", str(caller_root))
    monkeypatch.setenv("USERNAME", "barry")

    root, source, conflict = resolve_runtime_data_root(
        None, "HASHI4",
        query=lambda name: _task(None, identity=r"MACHINE\barry"),
        user_environment=lambda: str(persisted),
    )

    assert root == persisted
    assert source == "login_task_user_environment"
    assert conflict is True


def test_the_evidence_records_both_launch_commands():
    evidence = _evidence(
        "abc123", "6.0.0b1",
        (["C:/core/python.exe", "main.py"], {"install_id": "core-1"}),
        Path("C:/core/python.exe"),
        trigger="auto:staged",
        functions={"python": "C:/functions/python.exe", "installation": "fr-9",
                   "role": "functions"},
    )

    assert evidence["core"]["command"][0] == "C:/core/python.exe"
    assert evidence["functions"]["python"] == "C:/functions/python.exe"
    assert evidence["functions"]["command"] == ["C:/functions/python.exe"]
    assert evidence["functions"]["installation"] == "fr-9"
    assert evidence["trigger"] == "auto:staged"


def test_the_evidence_keeps_a_failed_functions_probe_visible():
    evidence = _evidence(
        "abc123", "6.0.0b1",
        (["C:/core/python.exe"], {}),
        Path("C:/core/python.exe"),
        functions={"error": "the functions probe is unavailable"},
    )

    assert evidence["functions"]["command"] == []
    assert "unavailable" in evidence["functions"]["identity_error"]


def test_the_functions_probe_reports_why_it_could_not_answer(tmp_path):
    probe = _functions_selection([sys.executable], tmp_path)

    assert "unavailable" in probe["error"]


def _write_handoff_record(home, nonce, *, commit, instance):
    """Write the record the coordinator leaves next to the receipt it hands down."""
    directory = Path(home) / "cold-start-handoff"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"handoff-{nonce}.json").write_text(
        json.dumps({
            "nonce": nonce,
            "commit": commit,
            "instance": instance,
            "coordinator_pid": os.getpid(),
            "created_at": time.time(),
        }),
        encoding="utf-8",
    )
    return Path(home)


def _stage_entry(monkeypatch, tmp_path, trigger, evidence=None):
    """Drive the stage subcommand with the gate and receipt stubbed out."""
    from tools import release_update

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "hashi"\nversion = "6.0.0b1"\n', encoding="utf-8",
    )
    locked = {"commit": "a" * 40, "trigger": trigger, "ok": True}
    seen: dict[str, object] = {}

    def gate(root, commit, *, instance_id, trigger):
        seen["trigger"] = trigger
        seen.setdefault("gate_calls", []).append(commit)
        return dict(locked)

    def prepare(**kwargs):
        seen["evidence"] = kwargs.get("cold_start_preflight")
        return {"ok": True, "state": "ready_to_reboot"}

    monkeypatch.setattr(release_update, "require_cold_start_preflight", gate)
    monkeypatch.setattr(release_update, "prepare_staged_release", prepare)

    root = tmp_path / "runtime-root"
    root.mkdir(exist_ok=True)
    monkeypatch.setattr(
        release_update, "resolve_runtime_data_root",
        lambda *args, **kwargs: (root, "login_task", False),
    )
    if evidence is not None:
        # A coordinator hands the receipt down together with the nonce it
        # carries in the environment; only that pair proves the gate ran.
        evidence = dict(evidence)
        evidence["handoff"] = evidence.get("handoff") or "handoff-token"
        if not evidence.get("runtime_data_root"):
            evidence["runtime_data_root"] = str(root)
        evidence.setdefault("core", {"python": "core-python"})
        evidence.setdefault("functions", {"command": ["functions-python"]})
        monkeypatch.setenv(release_update.HANDOFF_ENV, str(evidence["handoff"]))
        _write_handoff_record(
            tmp_path / "home", str(evidence["handoff"]),
            commit=str(evidence.get("commit") or ""), instance="HASHI4",
        )

    exit_code = release_update.main([
        "stage",
        "--code-root", str(repo),
        "--release-home", str(tmp_path / "home"),
        "--instance-id", "HASHI4",
        "--expected-commit", "a" * 40,
        "--trigger", trigger,
        *(["--cold-start-evidence", json.dumps(evidence)]
          if evidence is not None else []),
    ])
    return exit_code, seen, locked


def test_the_stage_entry_records_the_real_trigger(tmp_path, monkeypatch, capsys):
    exit_code, seen, _locked = _stage_entry(monkeypatch, tmp_path, "auto:staged")

    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert exit_code == 0
    assert payload["ok"] is True
    assert seen["trigger"] == "auto:staged"


def test_the_stage_receipt_carries_the_evidence_locked_before_the_switch(tmp_path, monkeypatch):
    _exit, seen, locked = _stage_entry(monkeypatch, tmp_path, "cli:stage")

    assert seen["evidence"] == locked


def _coordinator_receipt(**overrides):
    from tools import release_update

    receipt = {
        "kind": release_update.GATE_KIND,
        "ok": True,
        "commit": "a" * 40,
        "instance": "HASHI4",
        "trigger": "auto:staged",
        "runtime_data_root": "",
    }
    receipt.update(overrides)
    return receipt


def test_a_receipt_locked_by_the_coordinator_is_verified_not_regated(
    tmp_path, monkeypatch, capsys,
):
    """P1: the subcommand must not gate again after the source already moved."""
    exit_code, seen, _locked = _stage_entry(
        monkeypatch, tmp_path, "auto:staged",
        evidence=_coordinator_receipt(),
    )

    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert exit_code == 0
    assert payload["ok"] is True
    assert seen.get("gate_calls", []) == []
    assert seen["evidence"]["reused"] is True


def test_a_receipt_for_another_commit_is_refused(tmp_path, monkeypatch, capsys):
    exit_code, seen, _locked = _stage_entry(
        monkeypatch, tmp_path, "auto:staged",
        evidence=_coordinator_receipt(commit="b" * 40),
    )

    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert exit_code == 1
    assert payload["phase"] == "cold_start_evidence_stale"
    assert "evidence" not in seen
    assert seen.get("gate_calls", []) == []


def test_a_receipt_for_another_instance_is_refused(tmp_path, monkeypatch, capsys):
    exit_code, _seen, _locked = _stage_entry(
        monkeypatch, tmp_path, "auto:staged",
        evidence=_coordinator_receipt(instance="HASHI5"),
    )

    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert exit_code == 1
    assert payload["phase"] == "cold_start_evidence_stale"


def test_a_receipt_for_another_runtime_directory_is_refused(
    tmp_path, monkeypatch, capsys,
):
    from tools import release_update

    monkeypatch.setattr(
        release_update, "resolve_runtime_data_root",
        lambda *args, **kwargs: (tmp_path / "account-root", "login_task", False),
    )
    exit_code, _seen, _locked = _stage_entry(
        monkeypatch, tmp_path, "auto:staged",
        evidence=_coordinator_receipt(runtime_data_root=str(tmp_path / "somewhere")),
    )

    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert exit_code == 1
    assert payload["phase"] == "cold_start_evidence_stale"
    assert "another runtime directory" in payload["error"]


def _repo_with_two_commits(tmp_path):
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    run = lambda *a: subprocess.run(
        ["git", "-C", str(repo), *a], check=True, capture_output=True, text=True,
    )
    run("init", "-q")
    run("config", "user.email", "t@example.com")
    run("config", "user.name", "t")
    (repo / "f.txt").write_text("one\n", encoding="utf-8")
    run("add", "f.txt")
    run("commit", "-qm", "one")
    first = run("rev-parse", "HEAD").stdout.strip()
    (repo / "f.txt").write_text("two\n", encoding="utf-8")
    run("commit", "-qam", "two")
    second = run("rev-parse", "HEAD").stdout.strip()
    return repo, first, second


def test_a_receipt_without_the_coordinator_token_is_refused(tmp_path, monkeypatch, capsys):
    """P1: a caller that only writes the JSON cannot skip the gate."""
    from tools import release_update

    receipt = _coordinator_receipt()
    receipt["core"] = {"python": "c:/core/python.exe"}
    receipt["functions"] = {"command": ["c:/functions/python.exe"]}
    monkeypatch.delenv(release_update.HANDOFF_ENV, raising=False)
    with pytest.raises(release_update.ReleaseUpdateError) as caught:
        release_update._reuse_cold_start_evidence(
            json.dumps(receipt), commit="a" * 40, instance_id="HASHI4",
        )
    assert caught.value.phase == "cold_start_evidence_untrusted"


def test_a_receipt_missing_a_gate_field_is_refused(tmp_path, monkeypatch):
    """P1: an empty runtime directory used to skip the matching check."""
    from tools import release_update

    receipt = _coordinator_receipt(runtime_data_root="")
    receipt["handoff"] = "token"
    receipt["core"] = {"python": "c:/core/python.exe"}
    receipt["functions"] = {"command": ["c:/functions/python.exe"]}
    monkeypatch.setenv(release_update.HANDOFF_ENV, "token")
    with pytest.raises(release_update.ReleaseUpdateError) as caught:
        release_update._reuse_cold_start_evidence(
            json.dumps(receipt), commit="a" * 40, instance_id="HASHI4",
            home=_write_handoff_record(
                tmp_path / "home", "token", commit="a" * 40, instance="HASHI4",
            ),
        )
    assert caught.value.phase == "cold_start_evidence_invalid"
    assert "runtime_data_root" in caught.value.details["missing"]


def test_a_stale_receipt_puts_the_checkout_back(tmp_path, monkeypatch):
    """P1: the refusal must not leave the candidate commit deployed."""
    from tools import release_update

    repo, first, _second = _repo_with_two_commits(tmp_path)
    receipt = _coordinator_receipt(
        runtime_data_root=str(tmp_path / "elsewhere"),
        previous_commit=first,
        handoff="token",
        commit=_second,
    )
    receipt["core"] = {"python": "c:/core/python.exe"}
    receipt["functions"] = {"command": ["c:/functions/python.exe"]}
    monkeypatch.setenv(release_update.HANDOFF_ENV, "token")
    monkeypatch.setattr(
        release_update, "resolve_runtime_data_root",
        lambda *a, **k: (tmp_path / "runtime-root", "login_task", False),
    )
    with pytest.raises(release_update.ReleaseUpdateError) as caught:
        release_update._reuse_cold_start_evidence(
            json.dumps(receipt), commit=_second, instance_id="HASHI4",
            code_root=repo,
            home=_write_handoff_record(
                tmp_path / "home", "token", commit=_second, instance="HASHI4",
            ),
        )
    assert caught.value.phase == "cold_start_evidence_stale"
    assert caught.value.details["restored"] is True
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert head == first

def test_an_unreadable_task_never_falls_back_to_the_process_environment(
    tmp_path, monkeypatch,
):
    """P1: a denied task query used to hand the gate this process's root."""
    from orchestrator import deploy_cold_start as dcs

    caller = tmp_path / "caller-root"
    caller.mkdir()
    monkeypatch.setenv("HASHI_DATA_ROOT", str(caller))

    def denied(name):
        raise PermissionError("access denied")

    with pytest.raises(dcs.ColdStartBlocked) as caught:
        dcs.resolve_runtime_data_root(None, "HASHI4", query=denied)
    assert caught.value.code == "cold_start_runtime_root_unknown"
    assert "could not be read" in str(caught.value)


def test_an_empty_task_xml_is_refused_not_guessed(tmp_path, monkeypatch):
    """P1: schtasks returning nothing is not proof that the root is unknown-safe."""
    from orchestrator import deploy_cold_start as dcs

    caller = tmp_path / "caller-root"
    caller.mkdir()
    monkeypatch.setenv("HASHI_DATA_ROOT", str(caller))
    with pytest.raises(dcs.ColdStartBlocked) as caught:
        dcs.resolve_runtime_data_root(None, "HASHI4", query=lambda name: "")
    assert caught.value.code == "cold_start_runtime_root_unknown"


@pytest.mark.parametrize("allowed", [True, False], ids=["allow", "refuse"])
def test_full_deploy_hands_the_gate_to_the_child_or_keeps_old_head(
    tmp_path, monkeypatch, allowed
):
    from tests.test_deploy_cold_start_gate_order import _deployed_repo, _git
    from tools import release_update

    repo, deployed, candidate = _deployed_repo(tmp_path)
    root = tmp_path / "runtime"
    root.mkdir()
    gate_observations = []

    def gate(code_root, commit, *, instance_id, trigger):
        gate_observations.append((_git(code_root, "rev-parse", "HEAD"), commit))
        if not allowed:
            raise ColdStartBlocked("cold_start_runtime_unregistered", "candidate is not registered")
        return {
            "kind": release_update.GATE_KIND, "ok": True, "commit": commit,
            "instance": instance_id, "trigger": trigger, "runtime_data_root": str(root),
            "core": {"python": sys.executable}, "functions": {"command": [sys.executable]},
        }

    child_started = tmp_path / "child-started"
    child = tmp_path / "child.py"
    child.write_text(
        f'''import subprocess
import sys
from pathlib import Path

sys.path.insert(0, {str(ROOT)!r})
from tools import release_update

Path({str(child_started)!r}).touch()
assert sys.argv[1:3] == ["-m", "tools.release_update"]

def forbid_second_gate(*args, **kwargs):
    raise AssertionError("child must reuse the coordinator preflight")

def complete(adapter, *, expected_commit, expected_instance):
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    assert expected_commit == head == {candidate!r}
    assert expected_instance == "lane3-test"
    return dict(ok=True, completed_commit=head)

release_update.load_shared_token = lambda home: "fixture-only"
release_update.require_cold_start_preflight = forbid_second_gate
release_update.resolve_runtime_data_root = lambda *args: (Path({str(root)!r}), "login_task", False)
release_update.complete_runtime_release = complete
raise SystemExit(release_update.main(sys.argv[3:]))
''',
        encoding="utf-8",
    )
    monkeypatch.setattr(release_update, "require_cold_start_preflight", gate)
    monkeypatch.setattr(release_update, "load_shared_token", lambda home: "fixture-only")
    monkeypatch.setattr(release_update.LocalReleaseAdapter, "preflight", lambda self: None)
    monkeypatch.setattr(release_update, "_verify_release_source", lambda *args: None)
    kwargs = dict(
        code_root=repo, bridge_home=tmp_path / "home", instance_id="lane3-test",
        api_port=18804, runtime_command=[sys.executable, "-B", str(child)],
        trigger="cli:deploy",
    )

    if allowed:
        result = release_update.run_source_release(**kwargs)
        assert result["completed_commit"] == candidate
        assert result["cold_start_preflight"]["trigger"] == "cli:deploy"
        assert "handoff" not in result["cold_start_preflight"]
        assert child_started.exists()
        assert _git(repo, "rev-parse", "HEAD") == candidate
    else:
        with pytest.raises(release_update.ReleaseUpdateError) as caught:
            release_update.run_source_release(**kwargs)
        assert caught.value.details["cold_start"]["code"] == "cold_start_runtime_unregistered"
        assert not child_started.exists()
        assert _git(repo, "rev-parse", "HEAD") == deployed
    assert gate_observations == [(deployed, candidate)]


def test_a_never_registered_task_is_not_treated_as_unreadable():
    """A name the installer never used here is absent, not denied."""
    from orchestrator import deploy_cold_start as dcs

    definition = dcs.login_task_definition("ghost", probe=lambda name: ("", "missing"))

    assert definition == {}


def test_a_never_registered_task_lets_the_gate_fall_back_instead_of_blocking(
    tmp_path, monkeypatch,
):
    """P1: the operator's own root wins when there is no task to prove."""
    from orchestrator import deploy_cold_start as dcs

    caller = tmp_path / "caller-root"
    caller.mkdir()
    monkeypatch.setenv("HASHI_DATA_ROOT", str(caller))

    root, source, conflict = dcs.resolve_runtime_data_root(
        None, "ghost", probe=lambda name: ("", "missing"),
    )

    assert root == caller
    assert source != "login_task"
    assert conflict is False


def test_a_denied_task_stays_fail_closed(tmp_path, monkeypatch):
    """The same probe must still refuse a task that exists but cannot be read."""
    from orchestrator import deploy_cold_start as dcs

    caller = tmp_path / "caller-root"
    caller.mkdir()
    monkeypatch.setenv("HASHI_DATA_ROOT", str(caller))

    definition = dcs.login_task_definition(
        "secret", probe=lambda name: ("", "denied"),
    )
    assert definition.get("unreadable") is True

    with pytest.raises(dcs.ColdStartBlocked) as caught:
        dcs.resolve_runtime_data_root(None, "secret", probe=lambda name: ("", "denied"))
    assert caught.value.code == "cold_start_runtime_root_unknown"


@pytest.mark.parametrize(
    "returncode,stderr,expected",
    [
        (1, b"ERROR: The system cannot find the file specified.", "missing"),
        (1, "错误: 系统找不到指定的文件。".encode("utf-8"), "missing"),
        (1, b"ERROR: Access is denied.", "denied"),
        (1, "错误: 拒绝访问。".encode("utf-8"), "denied"),
        (1, b"ERROR: something else entirely", "unknown"),
        (0, b"", "ok"),
    ],
    ids=["missing-en", "missing-zh", "denied-en", "denied-zh", "unknown", "ok"],
)
def test_the_task_query_tells_missing_from_denied(returncode, stderr, expected):
    """Localised ``schtasks`` wording must land on the same two answers."""
    from types import SimpleNamespace

    from orchestrator import deploy_cold_start as dcs

    completed = SimpleNamespace(returncode=returncode, stdout=b"", stderr=stderr)

    assert dcs._classify_task_query(completed) == expected


def test_an_unknown_query_failure_stays_unreadable():
    """Anything we cannot classify keeps the old fail-closed answer."""
    from orchestrator import deploy_cold_start as dcs

    definition = dcs.login_task_definition(
        "weird", probe=lambda name: ("", "unknown"),
    )

    assert definition.get("unreadable") is True
