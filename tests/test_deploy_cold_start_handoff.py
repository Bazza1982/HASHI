"""Round 6: the handoff record proves provenance, and restores never destroy work."""
from __future__ import annotations

import json
import os
import subprocess
import time
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import release_update  # noqa: E402

COMMIT = "b" * 40
PREVIOUS = "a" * 40
INSTANCE = "HASHI4"
NONCE = "token"


def _receipt(**over):
    base = {
        "kind": release_update.GATE_KIND,
        "ok": True,
        "commit": COMMIT,
        "instance": INSTANCE,
        "runtime_data_root": "",
        "core": {"python": "c:/core/python.exe"},
        "functions": {"command": ["c:/functions/python.exe"]},
        "handoff": NONCE,
    }
    base.update(over)
    return base


def _write_record(home, *, commit=COMMIT, instance=INSTANCE, nonce=NONCE, pid=None, age=0):
    directory = Path(home) / release_update.HANDOFF_DIRNAME
    directory.mkdir(parents=True, exist_ok=True)
    record = {
        "nonce": nonce,
        "commit": commit,
        "instance": instance,
        "coordinator_pid": os.getppid() if pid is None else pid,
        "created_at": time.time() - age,
    }
    (directory / f"handoff-{nonce}.json").write_text(
        json.dumps(record), encoding="utf-8",
    )
    return Path(home)


def _refuse(monkeypatch, *, home, receipt, commit=COMMIT):
    monkeypatch.setenv(release_update.HANDOFF_ENV, NONCE)
    with pytest.raises(release_update.ReleaseUpdateError) as caught:
        release_update._reuse_cold_start_evidence(
            json.dumps(receipt), commit=commit, instance_id=INSTANCE, home=home,
        )
    return caught.value


def test_a_receipt_without_its_handoff_record_is_refused(tmp_path, monkeypatch):
    """P1: a pasted receipt has no record the coordinator wrote."""
    home = tmp_path / "home"
    home.mkdir()
    error = _refuse(monkeypatch, home=home, receipt=_receipt())
    assert error.phase == "cold_start_evidence_untrusted"


def test_a_stale_record_is_refused(tmp_path, monkeypatch):
    """P1: a record left by an earlier deployment cannot stand in for this one."""
    home = _write_record(tmp_path / "home", age=3600)
    error = _refuse(monkeypatch, home=home, receipt=_receipt())
    assert error.phase == "cold_start_evidence_untrusted"


def test_a_record_for_another_commit_is_refused(tmp_path, monkeypatch):
    """The record binds the receipt to one deployment, not just to a string."""
    home = _write_record(tmp_path / "home", commit=PREVIOUS)
    error = _refuse(monkeypatch, home=home, receipt=_receipt())
    assert error.phase == "cold_start_evidence_stale"


def test_the_record_is_consumed_by_the_deployment_that_used_it(tmp_path, monkeypatch):
    """A record left behind would let a second command replay the same gate."""
    home = _write_record(tmp_path / "home")
    monkeypatch.setenv(release_update.HANDOFF_ENV, NONCE)
    monkeypatch.setattr(
        release_update, "resolve_runtime_data_root",
        lambda _explicit, _instance: (Path("/srv/data"), "login_task", None),
    )
    evidence = release_update._reuse_cold_start_evidence(
        json.dumps(_receipt(runtime_data_root="/srv/data")),
        commit=COMMIT, instance_id=INSTANCE, home=home,
    )
    assert evidence["reused"] is True
    assert not (home / release_update.HANDOFF_DIRNAME / f"handoff-{NONCE}.json").exists()
    with pytest.raises(release_update.ReleaseUpdateError) as caught:
        release_update._reuse_cold_start_evidence(
            json.dumps(_receipt(runtime_data_root="/srv/data")),
            commit=COMMIT, instance_id=INSTANCE, home=home,
        )
    assert caught.value.phase == "cold_start_evidence_untrusted"


def test_the_binding_writes_the_record_and_the_environment(tmp_path):
    """Both entries share this one mechanism, so the deploy path gets it too."""
    home = tmp_path / "home"
    home.mkdir()
    _argv, env = release_update._cold_start_handoff(
        ["python", "-m", "tools.release_update"],
        {"BRIDGE_HOME": str(home), "HASHI_INSTANCE_ID": INSTANCE},
        evidence=_receipt(), trigger="auto:staged", previous_commit=PREVIOUS,
    )
    nonce = env[release_update.HANDOFF_ENV]
    assert nonce
    record = json.loads(
        (home / release_update.HANDOFF_DIRNAME / f"handoff-{nonce}.json").read_text(
            encoding="utf-8",
        ),
    )
    assert record["commit"] == COMMIT
    assert record["instance"] == INSTANCE
    assert record["coordinator_pid"] == os.getpid()


def test_the_deploy_entry_binds_the_receipt_before_handing_it_down(tmp_path):
    """Guard: the full entry shares the one handoff mechanism."""
    source = Path(release_update.__file__).read_text(encoding="utf-8")
    deploy = source[source.index("def run_source_release("):]
    deploy = deploy[: deploy.index("\ndef ", 10)]
    assert "_cold_start_handoff(" in deploy
    assert "env=pass_env" in deploy


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def run(*arguments):
        return subprocess.run(
            ["git", "-C", str(repo), *arguments],
            check=True, capture_output=True, text=True,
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
    (repo / "f.txt").write_text("three\n", encoding="utf-8")
    run("commit", "-qam", "three")
    third = run("rev-parse", "HEAD").stdout.strip()
    return repo, run, first, second, third


def test_a_restore_keeps_edits_written_after_the_switch(tmp_path):
    """P1: a hard reset must not delete work that appeared after the switch."""
    repo, run, first, second, _third = _repo(tmp_path)
    run("reset", "--hard", second)
    (repo / "f.txt").write_text("written after the switch\n", encoding="utf-8")
    blocked: dict = {}
    restored = release_update._restore_checkout(
        repo, first, switched_to=second, blocked=blocked,
    )
    assert restored is False
    assert blocked["reason"] == "worktree_dirty"
    assert (repo / "f.txt").read_text(encoding="utf-8") == "written after the switch\n"
    assert run("rev-parse", "HEAD").stdout.strip() == second


def test_a_restore_never_rewinds_a_checkout_it_does_not_own(tmp_path):
    """P1: another owner moving the checkout makes the rewind unsafe."""
    repo, run, first, second, third = _repo(tmp_path)
    blocked: dict = {}
    restored = release_update._restore_checkout(
        repo, first, switched_to=second, blocked=blocked,
    )
    assert restored is False
    assert blocked["reason"] == "checkout_moved"
    assert run("rev-parse", "HEAD").stdout.strip() == third
