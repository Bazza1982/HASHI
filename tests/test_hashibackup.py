"""`/hashibackup` - one instance's settings and memory as a restorable package.

The rules under test are the ones a person would rely on after a machine is
gone: the package holds settings and memory and nothing else, a password really
encrypts, a restore either completes or changes nothing, and a password never
becomes chat history.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator import hashibackup, ui_language
from orchestrator.agent_config_json import write_agent_config_json
from orchestrator.commands import hashibackup as command
from orchestrator.command_registry import load_runtime_commands
from orchestrator.command_scopes import SCOPE_GLOBAL, scope_spec
from orchestrator.config_json import ConfigDurabilityError, read_config_json
from orchestrator.pathing import resolve_path_value
from orchestrator.slash_command_audit import redact_args

POWERSHELL = shutil.which("powershell") or shutil.which("pwsh")

#: Everything a workspace of this fixture holds that must never travel.
OUT_OF_SCOPE = (
    "core_transcript.jsonl",
    "transcript.jsonl",
    "state.json",
    "tool_ledger.jsonl",
    "slash_command_audit.jsonl",
    "token_usage.jsonl",
    "devtest/scratch.py",
    ".venv/site.py",
    "node_modules/pkg/index.js",
    "shots/step1.png",
    "backend_state/queue.json",
)


def _write(path: Path, payload) -> None:
    """Write exact bytes: a text write would turn every newline into CRLF."""

    path.parent.mkdir(parents=True, exist_ok=True)
    data = payload if isinstance(payload, bytes) else payload.encode("utf-8")
    path.write_bytes(data)


def _make_database(path: Path, body: str) -> None:
    """A real SQLite database: packaging reads these through SQLite itself."""

    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, body TEXT)")
        connection.execute("INSERT INTO notes (body) VALUES (?)", (body,))
        connection.commit()
    finally:
        connection.close()


def _open_database(path: Path) -> sqlite3.Connection:
    """A live WAL connection, so committed rows stay in the ``-wal`` file."""

    connection = sqlite3.connect(str(path))
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, body TEXT)")
    connection.commit()
    return connection


def _notes(path: Path) -> list[str]:
    connection = sqlite3.connect(str(path))
    try:
        return [row[0] for row in connection.execute("SELECT body FROM notes ORDER BY id")]
    finally:
        connection.close()


def make_instance(root: Path, *, names=("alpha", "beta")) -> Path:
    """A small but realistic instance: config, workspaces, and noise."""

    root.mkdir(parents=True, exist_ok=True)
    records = []
    for index, name in enumerate(names):
        records.append(
            {
                "name": name,
                "workspace_dir": f"workspaces/{name}",
                "display_name": name.title(),
                "engine": "codex-cli" if index % 2 == 0 else "claude-cli",
                "model": "gpt-6.1-sol",
                "effort": "high",
                "access_scope": "workspace-write",
                "allowed_backends": [{"engine": "deepseek", "api_key_secret": f"{name}-key"}],
                "telegram_token_key": f"{name}-telegram",
                "api_key": "sk-should-never-travel",
                "password": "hunter2",
                "extra": {"note": "kept", "secret": "dropped"},
            }
        )
        workspace = root / "workspaces" / name
        _write(workspace / "agent.md", f"# {name} persona\n")
        _make_database(workspace / "bridge_memory.sqlite", f"{name} remembers this")
        _make_database(workspace / "memory_index.sqlite", f"{name} index")
        _write(workspace / "memory" / "memory_plus_state.json", '{"revision": 3}')
        _write(workspace / "memory" / "memory_plus_notepad.md", "- a note\n")
        _write(workspace / "memory" / "memory_plus_wiki" / "topic.md", "# topic\n")
        _write(workspace / "habits" / "h1.json", '{"id": "h1"}')
        for relative in OUT_OF_SCOPE:
            _write(workspace / relative, "noise")
    (root / "agents.json").write_text(
        json.dumps({"global": {"instance_id": "TESTOPS"}, "agents": records}, indent=2),
        encoding="utf-8",
    )
    return root


def members(path) -> list[str]:
    with zipfile.ZipFile(path) as archive:
        return archive.namelist()


# --------------------------------------------------------------------------- #
# What a package holds
# --------------------------------------------------------------------------- #


def test_a_package_carries_settings_memory_and_habits_and_nothing_else(tmp_path):
    home = make_instance(tmp_path / "bridge")

    report = hashibackup.build_package(home, code_root=None)

    names = members(report["path"])
    assert names[0] == "manifest.json"
    assert set(names) == {
        "manifest.json",
        "agents/alpha/agent.md",
        "agents/alpha/bridge_memory.sqlite",
        "agents/alpha/memory_index.sqlite",
        "agents/alpha/memory/memory_plus_state.json",
        "agents/alpha/memory/memory_plus_notepad.md",
        "agents/alpha/memory/memory_plus_wiki/topic.md",
        "agents/alpha/habits/h1.json",
        "agents/beta/agent.md",
        "agents/beta/bridge_memory.sqlite",
        "agents/beta/memory_index.sqlite",
        "agents/beta/memory/memory_plus_state.json",
        "agents/beta/memory/memory_plus_notepad.md",
        "agents/beta/memory/memory_plus_wiki/topic.md",
        "agents/beta/habits/h1.json",
    }
    packed_paths = [
        name.split("/", 2)[2] for name in names if name.startswith("agents/") and name.count("/") >= 2
    ]
    for excluded in OUT_OF_SCOPE:
        # Exact paths: "state.json" is not "memory/memory_plus_state.json".
        assert excluded not in packed_paths, excluded
    assert report["counts"] == {"agents": 2, "files": 14, "bytes": report["counts"]["bytes"]}
    with zipfile.ZipFile(report["path"]) as archive:
        manifest = json.loads(archive.read("manifest.json"))
    assert manifest["format_version"] == hashibackup.FORMAT_VERSION
    assert manifest["instance_id"] == "TESTOPS"
    assert [agent["name"] for agent in manifest["agents"]] == ["alpha", "beta"]
    assert manifest["agents"][0]["workspace"] == "alpha"


def test_agent_record_keeps_credential_references_and_drops_values(tmp_path):
    home = make_instance(tmp_path / "bridge", names=("alpha",))

    with zipfile.ZipFile(hashibackup.build_package(home, code_root=None)["path"]) as archive:
        record = json.loads(archive.read("manifest.json"))["agents"][0]["config"]

    assert record["telegram_token_key"] == "alpha-telegram"
    assert record["allowed_backends"][0]["api_key_secret"] == "alpha-key"
    assert record["extra"] == {"note": "kept"}
    assert "api_key" not in record
    assert "password" not in record


# --------------------------------------------------------------------------- #
# The container itself
# --------------------------------------------------------------------------- #


def test_a_plain_package_opens_in_another_unzip_implementation(tmp_path):
    home = make_instance(tmp_path / "bridge", names=("alpha",))
    report = hashibackup.build_package(home, code_root=None)

    if POWERSHELL is None:  # pragma: no cover - no second implementation here
        pytest.skip("no PowerShell to expand the archive with")
    target = tmp_path / "expanded"
    result = subprocess.run(
        [
            POWERSHELL,
            "-NoProfile",
            "-Command",
            f"Expand-Archive -LiteralPath '{report['path']}' -DestinationPath '{target}' -Force",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    restored = target / "agents" / "alpha" / "agent.md"
    assert restored.read_text(encoding="utf-8") == "# alpha persona\n"
    assert (target / "manifest.json").is_file()


def test_a_password_protected_package_needs_exactly_that_password(tmp_path):
    home = make_instance(tmp_path / "bridge", names=("alpha",))

    report = hashibackup.build_package(home, password="correct horse", code_root=None)

    raw = Path(report["path"]).read_bytes()
    assert b"# alpha persona" not in raw, "the member must not be readable in the clear"
    assert report["encrypted"] is True
    with zipfile.ZipFile(report["path"]) as archive:
        assert archive.getinfo("manifest.json").flag_bits & 0x1
        with pytest.raises(RuntimeError):
            archive.read("agents/alpha/agent.md")
        with pytest.raises(RuntimeError):
            archive.read("agents/alpha/agent.md", pwd=b"wrong")
        assert archive.read("agents/alpha/agent.md", pwd=b"correct horse") == b"# alpha persona\n"


# --------------------------------------------------------------------------- #
# The menu and the password prompt
# --------------------------------------------------------------------------- #


class _Message:
    def __init__(self, text: str = "", reply_to: Any = None):
        self.text = text
        self.reply_to_message = reply_to
        self.deleted = False

    async def delete(self) -> None:
        self.deleted = True


class _Update:
    def __init__(self, text="", *, user_id=1, chat_id=7, reply_to=None, surface=None):
        self.effective_user = SimpleNamespace(id=user_id)
        self.effective_chat = SimpleNamespace(id=chat_id)
        self.message = _Message(text, reply_to)
        self.effective_message = self.message
        if surface:
            self._hashi_session_surface = surface


class _Runtime:
    def __init__(self, home: Path | None):
        self.global_config = SimpleNamespace(
            bridge_home=str(home) if home else "", project_root="", authorized_id=1
        )
        self.replies: list[dict] = []

    def _is_authorized_user(self, user_id) -> bool:
        return user_id == 1

    async def _reply_text(self, update, text, **kwargs):
        self.replies.append({"text": text, **kwargs})
        return SimpleNamespace(message_id=len(self.replies))


class _Query:
    def __init__(self, data: str, *, input_text: str | None = None):
        self.data = data
        self.input_text = input_text
        self.answers: list[str] = []
        self.edits: list[str] = []

    async def answer(self, text: str = "", **kwargs) -> None:
        self.answers.append(text)

    async def edit_message_text(self, text, **kwargs) -> None:
        self.edits.append(text)


def _buttons(markup) -> list[tuple[str, str, dict]]:
    return [
        (button.text, button.callback_data, dict(button.api_kwargs or {}))
        for row in markup.inline_keyboard
        for button in row
    ]


def test_the_menu_offers_plain_and_password_packing_per_surface(tmp_path):
    home = make_instance(tmp_path / "bridge", names=("alpha",))
    runtime = _Runtime(home)

    telegram = _buttons(command.menu_markup(_Update(surface="telegram")))
    workbench = _buttons(command.menu_markup(_Update(surface="workbench")))

    assert ("hashibackup:build" in {data for _t, data, _k in telegram}) is True
    telegram_password = [k for text, data, k in telegram if data == "hashibackup:pswd"][0]
    workbench_password = [k for text, data, k in workbench if data == "hashibackup:pswd"][0]
    # A Telegram button cannot carry a value; the Workbench one can.
    assert telegram_password == {}
    assert workbench_password["hashi_text_input"]["max_length"] == 200


@pytest.mark.asyncio
async def test_packing_and_listing_from_the_menu(tmp_path):
    home = make_instance(tmp_path / "bridge", names=("alpha",))
    runtime = _Runtime(home)

    await command.hashibackup_command(runtime, _Update("/hashibackup"), SimpleNamespace(args=[]))
    assert "TESTOPS" not in runtime.replies[-1]["text"]
    assert runtime.replies[-1]["reply_markup"] is not None

    result = await command.hashibackup_command(
        runtime, _Update("/hashibackup plain"), SimpleNamespace(args=["plain"])
    )
    assert result["ok"] is True
    assert Path(result["path"]).is_file()
    assert "hashibackup.built" not in runtime.replies[-1]["text"]

    listed = await command.hashibackup_command(
        runtime, _Update("/hashibackup list"), SimpleNamespace(args=["list"])
    )
    assert listed["ok"] is True
    assert Path(result["path"]).name in runtime.replies[-1]["text"]


@pytest.mark.asyncio
async def test_a_password_reply_is_consumed_deleted_and_used(tmp_path):
    home = make_instance(tmp_path / "bridge", names=("alpha",))
    runtime = _Runtime(home)

    await command.hashibackup_command(
        runtime, _Update("/hashibackup pswd"), SimpleNamespace(args=["pswd"])
    )
    prompt_id = runtime.replies[-1]
    assert prompt_id["reply_markup"] is not None
    pending = getattr(runtime, command.PENDING_ATTRIBUTE)

    reply = _Update(
        "s3cret",
        reply_to=SimpleNamespace(message_id=pending["prompt_message_id"]),
    )
    assert command.is_pending_prompt_reply(runtime, reply) is True
    assert await command.handle_pending_reply(runtime, reply) is True
    assert reply.message.deleted is True
    assert getattr(runtime, command.PENDING_ATTRIBUTE, None) is None

    packages = hashibackup.list_packages(home)
    assert len(packages) == 1
    assert packages[0]["encrypted"] is True
    with zipfile.ZipFile(packages[0]["path"]) as archive:
        assert archive.read("agents/alpha/agent.md", pwd=b"s3cret") == b"# alpha persona\n"


@pytest.mark.asyncio
async def test_an_unrelated_reply_is_never_consumed(tmp_path):
    home = make_instance(tmp_path / "bridge", names=("alpha",))
    runtime = _Runtime(home)
    await command.hashibackup_command(
        runtime, _Update("/hashibackup pswd"), SimpleNamespace(args=["pswd"])
    )
    pending = getattr(runtime, command.PENDING_ATTRIBUTE)

    other = _Update("just chatting", reply_to=SimpleNamespace(message_id=pending["prompt_message_id"] + 99))
    assert command.is_pending_prompt_reply(runtime, other) is False
    assert await command.handle_pending_reply(runtime, other) is False
    assert other.message.deleted is False
    assert getattr(runtime, command.PENDING_ATTRIBUTE) is pending

    stranger = _Update(
        "s3cret", user_id=2, reply_to=SimpleNamespace(message_id=pending["prompt_message_id"])
    )
    assert await command.handle_pending_reply(runtime, stranger) is False
    assert stranger.message.deleted is False


@pytest.mark.asyncio
async def test_cancel_after_the_password_prompt_writes_nothing(tmp_path):
    home = make_instance(tmp_path / "bridge", names=("alpha",))
    runtime = _Runtime(home)
    await command.hashibackup_command(
        runtime, _Update("/hashibackup pswd"), SimpleNamespace(args=["pswd"])
    )
    pending = getattr(runtime, command.PENDING_ATTRIBUTE)

    reply = _Update("cancel", reply_to=SimpleNamespace(message_id=pending["prompt_message_id"]))
    assert await command.handle_pending_reply(runtime, reply) is True
    assert hashibackup.list_packages(home) == []
    assert reply.message.deleted is True


@pytest.mark.asyncio
async def test_an_inline_password_is_deleted_from_the_chat_and_redacted_from_the_audit(tmp_path):
    home = make_instance(tmp_path / "bridge", names=("alpha",))
    runtime = _Runtime(home)
    update = _Update("/hashibackup pswd hunter2")

    result = await command.hashibackup_command(runtime, update, SimpleNamespace(args=["pswd", "hunter2"]))

    assert update.message.deleted is True, "the message carrying the password must go"
    assert result["encrypted"] is True
    assert redact_args("hashibackup", ["pswd", "hunter2"]) == ["[redacted]"]


# --------------------------------------------------------------------------- #
# Restoring
# --------------------------------------------------------------------------- #


def _copy_into(home: Path, source: Path) -> Path:
    """Move a package into the instance's own backup directory."""

    hashibackup.backup_dir(home).mkdir(parents=True, exist_ok=True)
    target = hashibackup.backup_dir(home) / source.name
    shutil.copy2(source, target)
    return target


def test_restoring_rebuilds_settings_memory_and_config(tmp_path):
    source = make_instance(tmp_path / "origin", names=("alpha", "beta"))
    report = hashibackup.build_package(source, code_root=None)

    home = tmp_path / "target"
    package = _copy_into(home, Path(report["path"]))
    restored = hashibackup.restore_package(home, package)

    assert restored["files"] == 14
    assert [agent["name"] for agent in restored["agents"]] == ["alpha", "beta"]
    for name in ("alpha", "beta"):
        workspace = home / "workspaces" / name
        assert (workspace / "agent.md").read_text(encoding="utf-8") == f"# {name} persona\n"
        assert _notes(workspace / "bridge_memory.sqlite") == [f"{name} remembers this"]
        assert (workspace / "habits" / "h1.json").is_file()
    config = json.loads((home / "agents.json").read_text(encoding="utf-8"))
    assert [record["name"] for record in config["agents"]] == ["alpha", "beta"]
    assert config["agents"][0]["model"] == "gpt-6.1-sol"
    assert "api_key" not in config["agents"][0]


def test_a_failed_restore_leaves_the_instance_untouched(tmp_path, monkeypatch):
    source = make_instance(tmp_path / "origin", names=("alpha",))
    report = hashibackup.build_package(source, code_root=None)

    # An instance that already exists, with content of its own.
    home = tmp_path / "target"
    workspace = home / "workspaces" / "alpha"
    _write(workspace / "agent.md", "# live persona\n")
    _make_database(workspace / "bridge_memory.sqlite", "live memory")
    before_config = json.dumps({"global": {"instance_id": "KEEP"}, "agents": [{"name": "alpha", "model": "old"}]})
    (home / "agents.json").write_text(before_config, encoding="utf-8")
    before_agent = (workspace / "agent.md").read_bytes()

    package = _copy_into(home, Path(report["path"]))
    calls = {"count": 0}
    real_write = hashibackup._write_atomic

    def fail_second(target, payload, staging, index):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("disk went away")
        return real_write(target, payload, staging, index)

    monkeypatch.setattr(hashibackup, "_write_atomic", fail_second)

    with pytest.raises(hashibackup.BackupError) as caught:
        hashibackup.restore_package(home, package)

    assert caught.value.code == "hashibackup_restore_failed"
    assert (workspace / "agent.md").read_bytes() == before_agent
    assert _notes(workspace / "bridge_memory.sqlite") == ["live memory"]
    assert (home / "agents.json").read_text(encoding="utf-8") == before_config
    # No half-written leftovers either.
    assert sorted(p.name for p in (home / "backups" / "hashibackup").iterdir()) == [package.name]


def test_a_file_in_use_is_reported_by_name_and_nothing_changes(tmp_path, monkeypatch):
    source = make_instance(tmp_path / "origin", names=("alpha",))
    report = hashibackup.build_package(source, code_root=None)
    home = tmp_path / "target"
    package = _copy_into(home, Path(report["path"]))

    def locked(target, payload, staging, index):
        raise PermissionError(13, "in use", str(target))

    monkeypatch.setattr(hashibackup, "_write_atomic", locked)

    with pytest.raises(hashibackup.BackupError) as caught:
        hashibackup.restore_package(home, package)

    assert caught.value.code == "hashibackup_restore_locked"
    assert not (home / "workspaces" / "alpha" / "agent.md").exists()


def test_a_package_from_another_hashi_version_restores_with_a_note(tmp_path):
    source = make_instance(tmp_path / "origin", names=("alpha",))
    report = hashibackup.build_package(source, code_root=None)

    # Re-stamp the manifest as if an older HASHI had written it.
    rewritten = tmp_path / "older.zip"
    with zipfile.ZipFile(report["path"]) as archive:
        payloads = {name: archive.read(name) for name in archive.namelist()}
    manifest = json.loads(payloads["manifest.json"])
    manifest["created_with"] = {"hashi_version": "5.0.0"}
    payloads["manifest.json"] = json.dumps(manifest).encode()
    from orchestrator.hashibackup_zip import write_zip

    write_zip(rewritten, payloads.items())

    home = tmp_path / "target"
    restored = hashibackup.restore_package(home, _copy_into(home, rewritten))

    assert any("5.0.0" in note for note in restored["notes"])
    assert (home / "workspaces" / "alpha" / "agent.md").is_file()


def test_a_package_from_a_newer_format_is_refused_without_writes(tmp_path):
    source = make_instance(tmp_path / "origin", names=("alpha",))
    report = hashibackup.build_package(source, code_root=None)
    rewritten = tmp_path / "future.zip"
    with zipfile.ZipFile(report["path"]) as archive:
        payloads = {name: archive.read(name) for name in archive.namelist()}
    manifest = json.loads(payloads["manifest.json"])
    manifest["format_version"] = hashibackup.FORMAT_VERSION + 1
    payloads["manifest.json"] = json.dumps(manifest).encode()
    from orchestrator.hashibackup_zip import write_zip

    write_zip(rewritten, payloads.items())

    home = tmp_path / "target"
    with pytest.raises(hashibackup.BackupError) as caught:
        hashibackup.restore_package(home, rewritten)
    assert caught.value.code == "hashibackup_version_newer"
    assert not (home / "workspaces").exists()


def test_a_package_cannot_write_outside_an_agent_workspace(tmp_path):
    source = make_instance(tmp_path / "origin", names=("alpha",))
    report = hashibackup.build_package(source, code_root=None)
    rewritten = tmp_path / "hostile.zip"
    with zipfile.ZipFile(report["path"]) as archive:
        payloads = {name: archive.read(name) for name in archive.namelist()}
    manifest = json.loads(payloads["manifest.json"])
    manifest["agents"][0]["files"].append(
        {"path": "../../../evil.py", "archive": "agents/alpha/agent.md", "bytes": 1, "sha256": ""}
    )
    payloads["manifest.json"] = json.dumps(manifest).encode()
    from orchestrator.hashibackup_zip import write_zip

    write_zip(rewritten, payloads.items())

    home = tmp_path / "target"
    with pytest.raises(hashibackup.BackupError) as caught:
        hashibackup.restore_package(home, rewritten)
    assert caught.value.code == "hashibackup_package_invalid"
    assert not (home.parent / "evil.py").exists()
    assert not (home / "evil.py").exists()


# --------------------------------------------------------------------------- #
# Round 2: what a live instance must not lose
# --------------------------------------------------------------------------- #


def test_a_live_wal_database_travels_with_every_committed_row(tmp_path):
    """A package taken while an Agent runs must not miss WAL-only rows."""

    source = make_instance(tmp_path / "origin", names=("alpha",))
    database = source / "workspaces" / "alpha" / "bridge_memory.sqlite"
    live = _open_database(database)
    live.execute("INSERT INTO notes (body) VALUES ('committed into the wal')")
    live.commit()
    try:
        # Committed, yet still only in -wal: reading the file's bytes loses it.
        assert b"committed into the wal" not in database.read_bytes()
        report = hashibackup.build_package(source, code_root=None)
    finally:
        live.close()

    home = tmp_path / "target"
    restored = hashibackup.restore_package(home, _copy_into(home, Path(report["path"])))

    assert restored["files"] == 7
    assert _notes(home / "workspaces" / "alpha" / "bridge_memory.sqlite") == [
        "alpha remembers this",
        "committed into the wal",
    ]


def test_a_transiently_held_file_still_rolls_back(tmp_path, monkeypatch):
    """A handle that closes during the rollback must not defeat it."""

    source = make_instance(tmp_path / "origin", names=("alpha",))
    report = hashibackup.build_package(source, code_root=None)

    home = tmp_path / "target"
    workspace = home / "workspaces" / "alpha"
    _write(workspace / "agent.md", "# live persona\n")
    before = (workspace / "agent.md").read_bytes()
    package = _copy_into(home, Path(report["path"]))

    real_write = hashibackup._write_atomic
    calls = {"count": 0}

    def hold_briefly() -> None:
        with open(workspace / "agent.md", "rb"):
            time.sleep(0.3)

    holder = threading.Thread(target=hold_briefly)

    def fail_second(target, payload, staging, index):
        calls["count"] += 1
        if calls["count"] == 1:
            return real_write(target, payload, staging, index)
        holder.start()
        time.sleep(0.05)
        raise OSError("the second file could not be written")

    monkeypatch.setattr(hashibackup, "_write_atomic", fail_second)

    with pytest.raises(hashibackup.BackupError) as caught:
        hashibackup.restore_package(home, package)
    holder.join()

    assert caught.value.code == "hashibackup_restore_failed"
    assert (workspace / "agent.md").read_bytes() == before
    assert sorted(p.name for p in hashibackup.backup_dir(home).iterdir()) == [package.name]


def test_a_file_that_stays_open_is_reported_with_its_recovery_material(tmp_path, monkeypatch):
    """An incomplete rollback must not be swallowed, and must not delete its copies."""

    source = make_instance(tmp_path / "origin", names=("alpha",))
    report = hashibackup.build_package(source, code_root=None)

    home = tmp_path / "target"
    workspace = home / "workspaces" / "alpha"
    _write(workspace / "agent.md", "# live persona\n")
    before = (workspace / "agent.md").read_bytes()
    package = _copy_into(home, Path(report["path"]))

    real_write = hashibackup._write_atomic
    calls = {"count": 0}
    held: list = []

    def fail_second(target, payload, staging, index):
        calls["count"] += 1
        if calls["count"] == 1:
            return real_write(target, payload, staging, index)
        held.append(open(workspace / "agent.md", "rb"))
        raise OSError("the second file could not be written")

    monkeypatch.setattr(hashibackup, "_write_atomic", fail_second)

    try:
        with pytest.raises(hashibackup.BackupError) as caught:
            hashibackup.restore_package(home, package)
    finally:
        for handle in held:
            handle.close()

    assert caught.value.code == "hashibackup_restore_partial"
    assert "agent.md" in caught.value.message
    kept = Path(caught.value.detail)
    assert kept.is_dir() and kept.name.startswith(".restore-")
    assert [p.read_bytes() for p in kept.iterdir() if p.name.startswith("old-")] == [before]
    # Honest reporting: the file really is still the restored one.
    assert (workspace / "agent.md").read_bytes() != before


def test_a_restore_keeps_settings_that_only_this_machine_had(tmp_path):
    """A filtered package record must not wipe the target's own fields."""

    source = make_instance(tmp_path / "origin", names=("alpha",))
    report = hashibackup.build_package(source, code_root=None)

    home = tmp_path / "target"
    (home / "workspaces" / "alpha").mkdir(parents=True)
    (home / "agents.json").write_text(
        json.dumps(
            {
                "global": {"instance_id": "HERE", "workbench_port": 4545},
                "agents": [
                    {
                        "name": "alpha",
                        "model": "local-model",
                        "api_key": "target-only",
                        "local_flag": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    restored = hashibackup.restore_package(home, _copy_into(home, Path(report["path"])))

    config = json.loads((home / "agents.json").read_text(encoding="utf-8"))
    record = config["agents"][0]
    assert record["model"] == "gpt-6.1-sol"  # package settings win
    assert record["local_flag"] is True  # only this machine had it
    assert record["api_key"] == "target-only"  # a local credential is not wiped
    assert record["workspace_dir"] == "workspaces/alpha"
    assert config["global"]["instance_id"] == "HERE"  # identity stays local
    assert any("restored workspace" in note for note in restored["notes"])


def test_a_save_that_lands_during_the_restore_is_kept(tmp_path, monkeypatch):
    """A concurrent save must survive: the restore merges, it does not overwrite."""

    source = make_instance(tmp_path / "origin", names=("alpha",))
    report = hashibackup.build_package(source, code_root=None)

    home = tmp_path / "target"
    home.mkdir(parents=True, exist_ok=True)
    (home / "agents.json").write_text(
        json.dumps(
            {
                "global": {"instance_id": "HERE"},
                "agents": [{"name": "alpha", "model": "old", "workspace_dir": "workspaces/alpha"}],
            }
        ),
        encoding="utf-8",
    )
    package = _copy_into(home, Path(report["path"]))

    real_write = hashibackup._write_atomic
    saved = {"done": False}

    def save_then_write(target, payload, staging, index):
        if not saved["done"]:
            saved["done"] = True
            document = read_config_json(home / "agents.json")
            document_payload = dict(document)
            document_payload["agents"] = [
                *document_payload["agents"],
                {"name": "gamma", "workspace_dir": "workspaces/gamma"},
            ]
            write_agent_config_json(
                home / "agents.json", document_payload, expected_revision=document.revision
            )
        return real_write(target, payload, staging, index)

    monkeypatch.setattr(hashibackup, "_write_atomic", save_then_write)

    hashibackup.restore_package(home, package)

    config = json.loads((home / "agents.json").read_text(encoding="utf-8"))
    names = [record["name"] for record in config["agents"]]
    assert "gamma" in names
    alpha = next(record for record in config["agents"] if record["name"] == "alpha")
    assert alpha["model"] == "gpt-6.1-sol"


def test_a_custom_workspace_is_packaged_and_restored_here(tmp_path):
    """A legitimate workspace outside workspaces/ must travel, and land locally."""

    source = tmp_path / "origin"
    custom = tmp_path / "elsewhere" / "alice-home"
    _write(custom / "agent.md", "# alice persona\n")
    _make_database(custom / "bridge_memory.sqlite", "alice memory")
    _write(
        source / "agents.json",
        json.dumps(
            {
                "global": {"instance_id": "ORIGIN"},
                "agents": [
                    {"name": "alice", "workspace_dir": str(custom), "model": "gpt-6.1-sol"}
                ],
            },
            indent=2,
        ),
    )

    report = hashibackup.build_package(source, code_root=None)
    with zipfile.ZipFile(report["path"]) as archive:
        manifest = json.loads(archive.read("manifest.json"))
    assert manifest["agents"][0]["workspace"] == "alice-home"
    assert [item["path"] for item in manifest["agents"][0]["files"]] == [
        "agent.md",
        "bridge_memory.sqlite",
    ]

    home = tmp_path / "target"
    restored = hashibackup.restore_package(home, _copy_into(home, Path(report["path"])))

    workspace = home / "workspaces" / "alice-home"
    assert workspace.joinpath("agent.md").read_text(encoding="utf-8") == "# alice persona\n"
    assert _notes(workspace / "bridge_memory.sqlite") == ["alice memory"]
    assert restored["agents"][0]["workspace"] == "alice-home"
    config = json.loads((home / "agents.json").read_text(encoding="utf-8"))
    assert config["agents"][0]["workspace_dir"] == "workspaces/alice-home"


# --------------------------------------------------------------------------- #
# Landing, merge and durability
# --------------------------------------------------------------------------- #


def _make_named_instance(root: Path, records: list[dict]) -> Path:
    """An instance whose Agents live wherever the records say."""

    root.mkdir(parents=True, exist_ok=True)
    (root / "agents.json").write_text(
        json.dumps({"global": {"instance_id": "ORIGIN"}, "agents": records}, indent=2),
        encoding="utf-8",
    )
    return root


def test_two_custom_workspaces_that_share_a_folder_name_stay_apart(tmp_path):
    """Two Agents\' custom directories must not merge into one on restore."""

    source = tmp_path / "origin"
    for zone, name in (("zone-a", "tina"), ("zone-b", "tomo")):
        workspace = tmp_path / zone / "memory-home"
        _write(workspace / "agent.md", f"# {name} persona\n")
        _make_database(workspace / "bridge_memory.sqlite", f"{name} memory")
    _make_named_instance(
        source,
        [
            {"name": "tina", "workspace_dir": str(tmp_path / "zone-a" / "memory-home")},
            {"name": "tomo", "workspace_dir": str(tmp_path / "zone-b" / "memory-home")},
        ],
    )

    report = hashibackup.build_package(source, code_root=None)
    with zipfile.ZipFile(report["path"]) as archive:
        manifest = json.loads(archive.read("manifest.json"))
    labels = [agent["workspace"] for agent in manifest["agents"]]
    assert labels == ["memory-home", "memory-home-2"], "one landing folder per directory"

    home = tmp_path / "target"
    restored = hashibackup.restore_package(home, _copy_into(home, Path(report["path"])))

    assert [agent["workspace"] for agent in restored["agents"]] == labels
    tina = home / "workspaces" / "memory-home"
    tomo = home / "workspaces" / "memory-home-2"
    assert (tina / "agent.md").read_text(encoding="utf-8") == "# tina persona\n"
    assert (tomo / "agent.md").read_text(encoding="utf-8") == "# tomo persona\n"
    assert _notes(tina / "bridge_memory.sqlite") == ["tina memory"]
    assert _notes(tomo / "bridge_memory.sqlite") == ["tomo memory"]
    config = json.loads((home / "agents.json").read_text(encoding="utf-8"))
    assert {record["name"]: record["workspace_dir"] for record in config["agents"]} == {
        "tina": "workspaces/memory-home",
        "tomo": "workspaces/memory-home-2",
    }


def test_a_restore_never_takes_over_another_agents_workspace(tmp_path):
    """The folder this instance already gave an Agent is not handed to another."""

    source = tmp_path / "origin"
    custom = tmp_path / "elsewhere" / "memory-home"
    _write(custom / "agent.md", "# tina persona\n")
    _make_database(custom / "bridge_memory.sqlite", "tina memory")
    _make_named_instance(
        source,
        [{"name": "tina", "workspace_dir": str(custom), "model": "gpt-6.1-sol"}],
    )
    report = hashibackup.build_package(source, code_root=None)

    home = tmp_path / "target"
    occupied = home / "workspaces" / "memory-home"
    _write(occupied / "agent.md", "# beta persona\n")
    _make_database(occupied / "bridge_memory.sqlite", "beta memory")
    (home / "agents.json").write_text(
        json.dumps(
            {
                "global": {"instance_id": "HERE"},
                "agents": [{"name": "beta", "workspace_dir": "workspaces/memory-home"}],
            }
        ),
        encoding="utf-8",
    )
    before = (occupied / "agent.md").read_bytes()

    restored = hashibackup.restore_package(home, _copy_into(home, Path(report["path"])))

    assert (occupied / "agent.md").read_bytes() == before, "beta keeps its own persona"
    assert _notes(occupied / "bridge_memory.sqlite") == ["beta memory"]
    landed = home / "workspaces" / "memory-home-2"
    assert (landed / "agent.md").read_text(encoding="utf-8") == "# tina persona\n"
    assert _notes(landed / "bridge_memory.sqlite") == ["tina memory"]
    assert restored["agents"][0]["workspace"] == "memory-home-2"
    assert any("belongs to beta" in note for note in restored["notes"])
    config = json.loads((home / "agents.json").read_text(encoding="utf-8"))
    dirs = {record["name"]: record["workspace_dir"] for record in config["agents"]}
    assert dirs == {"beta": "workspaces/memory-home", "tina": "workspaces/memory-home-2"}


def test_a_restore_keeps_nested_settings_that_only_this_machine_had(tmp_path):
    """A nested object must merge, not be replaced by the packaged copy."""

    source = tmp_path / "origin"
    _write(source / "workspaces" / "alpha" / "agent.md", "# alpha persona\n")
    _make_named_instance(
        source,
        [
            {
                "name": "alpha",
                "workspace_dir": "workspaces/alpha",
                "model": "gpt-6.1-sol",
                "extra": {"note": "packaged", "inner": {"shared": "new"}},
            }
        ],
    )
    report = hashibackup.build_package(source, code_root=None)

    home = tmp_path / "target"
    (home / "workspaces" / "alpha").mkdir(parents=True)
    (home / "agents.json").write_text(
        json.dumps(
            {
                "global": {"instance_id": "HERE"},
                "agents": [
                    {
                        "name": "alpha",
                        "workspace_dir": "workspaces/alpha",
                        "model": "local-model",
                        "extra": {
                            "note": "local",
                            "local_only": "keep",
                            "inner": {"shared": "old", "deep": 1},
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    hashibackup.restore_package(home, _copy_into(home, Path(report["path"])))

    record = json.loads((home / "agents.json").read_text(encoding="utf-8"))["agents"][0]
    assert record["model"] == "gpt-6.1-sol"
    assert record["extra"]["note"] == "packaged", "package settings win"
    assert record["extra"]["local_only"] == "keep", "a local nested field survives"
    assert record["extra"]["inner"] == {"shared": "new", "deep": 1}


def test_a_published_configuration_is_not_undone_when_the_flush_fails(tmp_path, monkeypatch):
    """A committed publish stays committed: no stale snapshot, no lost save."""

    source = make_instance(tmp_path / "origin", names=("alpha",))
    report = hashibackup.build_package(source, code_root=None)

    home = tmp_path / "target"
    home.mkdir(parents=True, exist_ok=True)
    (home / "agents.json").write_text(
        json.dumps(
            {
                "global": {"instance_id": "HERE"},
                "agents": [
                    {"name": "alpha", "model": "old", "workspace_dir": "workspaces/alpha"}
                ],
            }
        ),
        encoding="utf-8",
    )
    package = _copy_into(home, Path(report["path"]))

    real_write = hashibackup._write_atomic
    real_publish = hashibackup.write_agent_config_json
    saved = {"done": False}

    def save_then_write(target, payload, staging, index):
        if not saved["done"]:
            saved["done"] = True
            document = read_config_json(home / "agents.json")
            document_payload = dict(document)
            document_payload["agents"] = [
                *document_payload["agents"],
                {"name": "gamma", "workspace_dir": "workspaces/gamma"},
            ]
            real_publish(
                home / "agents.json",
                document_payload,
                expected_revision=document.revision,
            )
        return real_write(target, payload, staging, index)

    def publish_then_fail(path, payload, **kwargs):
        real_publish(path, payload, **kwargs)
        raise ConfigDurabilityError(
            "configuration was published, but directory synchronization failed"
        )

    monkeypatch.setattr(hashibackup, "_write_atomic", save_then_write)
    monkeypatch.setattr(hashibackup, "write_agent_config_json", publish_then_fail)

    with pytest.raises(hashibackup.BackupError) as caught:
        hashibackup.restore_package(home, package)

    assert caught.value.code == "hashibackup_restore_durability"
    config = json.loads((home / "agents.json").read_text(encoding="utf-8"))
    names = [record["name"] for record in config["agents"]]
    assert "gamma" in names, "a save that landed during the restore must survive"
    alpha = next(record for record in config["agents"] if record["name"] == "alpha")
    assert alpha["model"] == "gpt-6.1-sol", "the publish that already happened stays"
    # The files match the published configuration and stay, with recovery copies.
    assert (home / "workspaces" / "alpha" / "agent.md").read_text(encoding="utf-8") == (
        "# alpha persona\n"
    )
    staging = [
        path
        for path in (home / "backups" / "hashibackup").iterdir()
        if path.name.startswith(".restore-")
    ]
    assert len(staging) == 1
    assert caught.value.detail == str(staging[0])


def test_a_workspace_claimed_during_the_restore_is_refused_not_overwritten(
    tmp_path, monkeypatch
):
    """A folder handed to another Agent mid-restore must stop the restore.

    The plan is made from ``agents.json`` as it was when the restore started.  A
    save that lands before the first write can hand that folder to somebody else,
    and the restore must notice before it publishes - and put back what it wrote.
    """

    source = make_instance(tmp_path / "origin", names=("alpha",))
    report = hashibackup.build_package(source, code_root=None)

    home = tmp_path / "target"
    home.mkdir(parents=True, exist_ok=True)
    (home / "agents.json").write_text(
        json.dumps({"global": {"instance_id": "HERE"}, "agents": []}), encoding="utf-8"
    )
    package = _copy_into(home, Path(report["path"]))

    claimed = {"done": False}
    real_write = hashibackup._write_atomic

    def claim_then_write(target_path, payload, staging, index):
        if not claimed["done"]:
            claimed["done"] = True
            document = read_config_json(home / "agents.json")
            document_payload = dict(document)
            document_payload["agents"] = [
                *document_payload["agents"],
                {"name": "beta", "workspace_dir": "workspaces/alpha"},
            ]
            write_agent_config_json(
                home / "agents.json", document_payload, expected_revision=document.revision
            )
            _write(home / "workspaces" / "alpha" / "agent.md", "# beta persona\n")
        return real_write(target_path, payload, staging, index)

    monkeypatch.setattr(hashibackup, "_write_atomic", claim_then_write)

    with pytest.raises(hashibackup.BackupError) as caught:
        hashibackup.restore_package(home, package)

    assert caught.value.code == "hashibackup_restore_conflict"
    assert "changed hands" in caught.value.message and "beta" in caught.value.message
    workspace = home / "workspaces" / "alpha"
    assert (workspace / "agent.md").read_bytes() == b"# beta persona\n", "beta keeps its folder"
    assert not (workspace / "bridge_memory.sqlite").exists(), "nothing of alpha is left behind"
    config = json.loads((home / "agents.json").read_text(encoding="utf-8"))
    assert [record["name"] for record in config["agents"]] == ["beta"]


def test_a_rollback_never_overwrites_what_somebody_else_wrote_meanwhile(
    tmp_path, monkeypatch
):
    """Going back must not clobber bytes another writer put there after us."""

    source = make_instance(tmp_path / "origin", names=("alpha",))
    report = hashibackup.build_package(source, code_root=None)

    home = tmp_path / "target"
    home.mkdir(parents=True, exist_ok=True)
    (home / "agents.json").write_text(
        json.dumps({"global": {"instance_id": "HERE"}, "agents": []}), encoding="utf-8"
    )
    package = _copy_into(home, Path(report["path"]))

    calls = {"count": 0}
    real_write = hashibackup._write_atomic

    def claim_then_write(target_path, payload, staging, index):
        calls["count"] += 1
        if calls["count"] == 1:
            document = read_config_json(home / "agents.json")
            document_payload = dict(document)
            document_payload["agents"] = [
                *document_payload["agents"],
                {"name": "beta", "workspace_dir": "workspaces/alpha"},
            ]
            write_agent_config_json(
                home / "agents.json", document_payload, expected_revision=document.revision
            )
        elif calls["count"] == 2:
            # beta saves again over the file this restore just wrote.
            _write(home / "workspaces" / "alpha" / "agent.md", "# beta persona v2\n")
        return real_write(target_path, payload, staging, index)

    monkeypatch.setattr(hashibackup, "_write_atomic", claim_then_write)

    with pytest.raises(hashibackup.BackupError) as caught:
        hashibackup.restore_package(home, package)

    assert caught.value.code == "hashibackup_restore_partial"
    assert "agent.md" in caught.value.message
    assert (
        home / "workspaces" / "alpha" / "agent.md"
    ).read_bytes() == b"# beta persona v2\n", "beta's newer bytes are kept"


def test_a_restore_leaves_only_the_packages_memory_behind(tmp_path):
    """Effective memory equals the package; what it does not carry is kept, not deleted."""

    source = make_instance(tmp_path / "origin", names=("alpha",))
    report = hashibackup.build_package(source, code_root=None)

    home = tmp_path / "target"
    workspace = home / "workspaces" / "alpha"
    _write(workspace / "agent.md", "# live persona\n")
    _make_database(workspace / "bridge_memory.sqlite", "live memory")
    _write(workspace / "memory" / "memory_plus_index.json", '{"added_after": true}')
    _write(workspace / "memory" / "memory_plus_wiki" / "later.md", "# after the backup\n")
    _write(workspace / "memory" / "memory_plus_diagnostics.jsonl", "{}\n")
    _write(workspace / "habits" / "h9.json", '{"id": "h9"}')
    package = _copy_into(home, Path(report["path"]))

    restored = hashibackup.restore_package(home, package)

    assert _notes(workspace / "bridge_memory.sqlite") == ["alpha remembers this"]
    assert (workspace / "memory" / "memory_plus_wiki" / "topic.md").is_file()
    assert not (workspace / "memory" / "memory_plus_wiki" / "later.md").exists()
    assert not (workspace / "memory" / "memory_plus_index.json").exists()
    assert (workspace / "habits" / "h1.json").is_file()
    assert not (workspace / "habits" / "h9.json").exists()
    # A runtime artefact outside the package scope is not memory: leave it alone.
    assert (workspace / "memory" / "memory_plus_diagnostics.jsonl").is_file()

    kept = [
        path
        for path in hashibackup.backup_dir(home).iterdir()
        if path.name.startswith("replaced-")
    ]
    assert len(kept) == 1, "the files taken out of the workspace are kept"
    assert (kept[0] / "alpha" / "memory" / "memory_plus_wiki" / "later.md").read_text(
        encoding="utf-8"
    ) == "# after the backup\n"
    assert (kept[0] / "alpha" / "habits" / "h9.json").is_file()
    assert any("kept in" in note for note in restored["notes"])


def test_a_failed_restore_puts_the_moved_aside_memory_back(tmp_path, monkeypatch):
    """Memory taken out of the workspace is rolled back with everything else."""

    source = make_instance(tmp_path / "origin", names=("alpha",))
    report = hashibackup.build_package(source, code_root=None)

    home = tmp_path / "target"
    workspace = home / "workspaces" / "alpha"
    _write(workspace / "memory" / "memory_plus_wiki" / "later.md", "# after the backup\n")
    _write(workspace / "habits" / "h9.json", '{"id": "h9"}')
    package = _copy_into(home, Path(report["path"]))

    def refuse(*args, **kwargs):
        raise hashibackup.BackupError("hashibackup_restore_failed", "publish went away")

    monkeypatch.setattr(hashibackup, "_publish_restored_records", refuse)

    with pytest.raises(hashibackup.BackupError) as caught:
        hashibackup.restore_package(home, package)

    assert caught.value.code == "hashibackup_restore_failed"
    assert (
        workspace / "memory" / "memory_plus_wiki" / "later.md"
    ).read_text(encoding="utf-8") == "# after the backup\n"
    assert (workspace / "habits" / "h9.json").is_file()
    assert not (workspace / "agent.md").exists()
    assert not [
        path
        for path in hashibackup.backup_dir(home).iterdir()
        if path.name.startswith("replaced-")
    ], "a rollback that worked leaves no kept folder behind"


def test_a_rollback_never_overwrites_memory_that_reappeared_meanwhile(
    tmp_path, monkeypatch
):
    """A file taken out of the workspace is not slammed back over a newer copy."""

    source = make_instance(tmp_path / "origin", names=("alpha",))
    report = hashibackup.build_package(source, code_root=None)

    home = tmp_path / "target"
    workspace = home / "workspaces" / "alpha"
    later = workspace / "memory" / "memory_plus_wiki" / "later.md"
    _write(later, "# before the backup\n")
    package = _copy_into(home, Path(report["path"]))

    def save_then_fail(*args, **kwargs):
        # The live Agent writes a fresh note after the restore moved the old
        # one aside, and only then does the restore fail.
        _write(later, "# written during the restore\n")
        raise hashibackup.BackupError("hashibackup_restore_failed", "publish went away")

    monkeypatch.setattr(hashibackup, "_publish_restored_records", save_then_fail)

    with pytest.raises(hashibackup.BackupError) as caught:
        hashibackup.restore_package(home, package)

    assert later.read_text(encoding="utf-8") == "# written during the restore\n"
    assert caught.value.code == "hashibackup_restore_partial"
    assert "later.md" in str(caught.value)
    kept = [
        path
        for path in hashibackup.backup_dir(home).iterdir()
        if path.name.startswith("replaced-")
    ]
    assert kept, "the copy taken out of the workspace is still kept"
    assert (
        kept[0] / "alpha" / "memory" / "memory_plus_wiki" / "later.md"
    ).read_text(encoding="utf-8") == "# before the backup\n"


def test_an_incomplete_package_leaves_the_memory_it_could_not_carry(
    tmp_path, monkeypatch
):
    """'The package does not carry it' and 'the package could not' differ."""

    source = make_instance(tmp_path / "origin", names=("alpha",))
    big = source / "workspaces" / "alpha" / "memory" / "memory_plus_wiki" / "big.md"
    _write(big, "#" * 100_000)

    real_limit = hashibackup.MAX_FILE_BYTES
    monkeypatch.setattr(hashibackup, "MAX_FILE_BYTES", 32 * 1024)
    try:
        report = hashibackup.build_package(source, code_root=None)
    finally:
        monkeypatch.setattr(hashibackup, "MAX_FILE_BYTES", real_limit)

    assert {
        "agent": "alpha",
        "path": "memory/memory_plus_wiki/big.md",
        "reason": "too_large",
    } in (report["skipped"])

    home = tmp_path / "target"
    workspace = home / "workspaces" / "alpha"
    own = workspace / "memory" / "memory_plus_wiki" / "big.md"
    _write(own, "# this instance's own copy\n")
    # A file the source never had is still evidence of stale memory.
    displaced = workspace / "memory" / "memory_plus_wiki" / "later.md"
    _write(displaced, "# after the backup\n")
    package = _copy_into(home, Path(report["path"]))

    restored = hashibackup.restore_package(home, package)

    assert own.read_text(encoding="utf-8") == "# this instance's own copy\n"
    assert (workspace / "memory" / "memory_plus_wiki" / "topic.md").is_file()
    assert not displaced.exists()
    assert any("could not carry" in note for note in restored["notes"])


def test_a_rollback_move_never_replaces_a_file_that_appears_at_the_last_moment(
    tmp_path, monkeypatch
):
    """Checking the path and putting the file back is one operation, not two."""

    source = make_instance(tmp_path / "origin", names=("alpha",))
    report = hashibackup.build_package(source, code_root=None)

    home = tmp_path / "target"
    workspace = home / "workspaces" / "alpha"
    later = workspace / "memory" / "memory_plus_wiki" / "later.md"
    _write(later, "# before the backup\n")
    package = _copy_into(home, Path(report["path"]))

    real_link = os.link
    real_replace = os.replace

    def racing(move):
        def wrapper(origin, target, *args, **kwargs):
            # The live Agent saves at the very instant the rollback puts the
            # older copy back: after any check, before the swap lands.
            if Path(target) == later and not later.exists():
                _write(later, "# written during the restore\n")
            return move(origin, target, *args, **kwargs)

        return wrapper

    monkeypatch.setattr(hashibackup.os, "link", racing(real_link))
    monkeypatch.setattr(hashibackup.os, "replace", racing(real_replace))

    def fail_publish(*args, **kwargs):
        raise hashibackup.BackupError("hashibackup_restore_failed", "publish went away")

    monkeypatch.setattr(hashibackup, "_publish_restored_records", fail_publish)

    with pytest.raises(hashibackup.BackupError) as caught:
        hashibackup.restore_package(home, package)

    assert later.read_text(encoding="utf-8") == "# written during the restore\n"
    assert caught.value.code == "hashibackup_restore_partial"
    assert "later.md" in str(caught.value)
    kept = [
        path
        for path in hashibackup.backup_dir(home).iterdir()
        if path.name.startswith("replaced-")
    ]
    assert kept, "the older copy is kept rather than thrown away"
    assert (
        kept[0] / "alpha" / "memory" / "memory_plus_wiki" / "later.md"
    ).read_text(encoding="utf-8") == "# before the backup\n"


@pytest.mark.parametrize("custom_workspace", [False, True])
def test_a_package_that_could_not_read_a_workspace_leaves_this_instances_memory(
    tmp_path, custom_workspace
):
    """'The package has no copy' is not evidence that the memory is stale."""

    source = make_instance(tmp_path / "origin", names=("alpha",))
    shutil.rmtree(source / "workspaces" / "alpha")
    report = hashibackup.build_package(source, code_root=None)
    assert any(
        row["reason"] == "workspace_missing" and row["agent"] == "alpha"
        for row in report["skipped"]
    )

    home = tmp_path / "target"
    workspace_setting = (
        "@home/local-memory/alpha-live" if custom_workspace else "workspaces/alpha"
    )
    workspace = resolve_path_value(workspace_setting, config_dir=home, bridge_home=home)
    relative = Path("memory/memory_plus_wiki/later.md")
    _write(workspace / relative, "# this instance's own copy\n")
    config_path = home / "agents.json"
    if custom_workspace:
        _write(config_path, json.dumps({
            "global": {},
            "agents": [{"name": "alpha", "workspace_dir": workspace_setting, "model": "target-model"}],
        }))
    package = _copy_into(home, Path(report["path"]))

    restored = hashibackup.restore_package(home, package)

    record = read_config_json(config_path)["agents"][0]
    assert record["model"] == "gpt-6.1-sol"
    assert record["workspace_dir"] == workspace_setting
    active_workspace = resolve_path_value(record["workspace_dir"], config_dir=home, bridge_home=home)
    assert (active_workspace / relative).read_text(encoding="utf-8") == "# this instance's own copy\n"
    assert restored["agents"][0]["files"] == 0
    receipt = command._restore_report_text(restored)
    assert "could not read this Agent" in receipt
    assert "Any existing workspace and memory were kept." in receipt
    assert "now uses its restored workspace" not in receipt
    assert not [
        path
        for path in hashibackup.backup_dir(home).iterdir()
        if path.name.startswith("replaced-")
    ], "nothing is taken out of a workspace the package never saw"


def test_a_settings_only_restore_keeps_its_workspace_reserved_for_its_agent(tmp_path):
    source = make_instance(tmp_path / "origin")
    shutil.rmtree(source / "workspaces" / "alpha")
    report = hashibackup.build_package(source, code_root=None)
    home = tmp_path / "target"
    config = home / "agents.json"
    _write(config, json.dumps({
        "global": {},
        "agents": [{"name": "alpha", "workspace_dir": "workspaces/beta"}],
    }))
    existing_memory = home / "workspaces/beta/bridge_memory.sqlite"
    _make_database(existing_memory, "alpha's local memory")

    hashibackup.restore_package(home, _copy_into(home, Path(report["path"])))

    records = {row["name"]: row for row in read_config_json(config)["agents"]}
    assert records["alpha"]["workspace_dir"] == "workspaces/beta"
    assert _notes(existing_memory) == ["alpha's local memory"]
    assert records["beta"]["workspace_dir"] == "workspaces/beta-2"
    assert _notes(home / "workspaces/beta-2/bridge_memory.sqlite") == ["beta remembers this"]


def test_a_package_that_had_to_leave_files_behind_is_not_evidence_of_stale():
    """Skipped paths are per Agent, and a truncated folder covers its files."""

    manifest = {
        "skipped": [
            {"agent": "Alpha", "path": "memory/memory_plus_wiki/big.md", "reason": "too_large"},
            {"agent": "alpha", "path": "habits", "reason": "too_many_habits"},
            {"agent": "gamma", "path": "workspaces/gamma", "reason": "workspace_missing"},
            {"agent": "beta", "path": "memory/memory_plus_state.json", "reason": "too_large"},
        ]
    }
    scope = hashibackup.unpackaged_scope(manifest)

    alpha = scope["alpha"]
    assert hashibackup._is_unpackaged("memory/memory_plus_wiki/big.md", alpha)
    assert hashibackup._is_unpackaged("habits/h7.json", alpha)
    assert not hashibackup._is_unpackaged("memory/memory_plus_wiki/later.md", alpha)
    # Another Agent's skipped file says nothing about this one's memory.
    assert not hashibackup._is_unpackaged("memory/memory_plus_state.json", alpha)
    assert hashibackup._is_unpackaged("memory/memory_plus_state.json", scope["beta"])
    assert not hashibackup._is_unpackaged("memory/memory_plus_wiki/later.md", None)
    # A workspace the packager could not read is unknown in every direction.
    assert hashibackup._is_unpackaged("memory/memory_plus_wiki/later.md", scope["gamma"])
    assert hashibackup._is_unpackaged("habits/h7.json", scope["gamma"])


# --------------------------------------------------------------------------- #
# Usage
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_restore_needs_a_package_name_and_unknown_options_get_the_usage(tmp_path):
    home = make_instance(tmp_path / "bridge", names=("alpha",))
    runtime = _Runtime(home)

    missing = await command.hashibackup_command(
        runtime, _Update("/hashibackup restore"), SimpleNamespace(args=["restore"])
    )
    assert missing["ok"] is False
    assert ui_language.tr("hashibackup.error.restore_needs_name") in runtime.replies[-1]["text"]

    unknown = await command.hashibackup_command(
        runtime, _Update("/hashibackup nonsense"), SimpleNamespace(args=["nonsense"])
    )
    assert unknown["ok"] is False
    assert ui_language.tr("hashibackup.usage") in runtime.replies[-1]["text"]


@pytest.mark.asyncio
async def test_a_missing_package_is_reported(tmp_path):
    home = make_instance(tmp_path / "bridge", names=("alpha",))
    runtime = _Runtime(home)

    result = await command.hashibackup_command(
        runtime,
        _Update("/hashibackup restore nosuch.zip"),
        SimpleNamespace(args=["restore", "nosuch.zip"]),
    )

    assert result["ok"] is False
    assert result["error_code"] == "hashibackup_missing"


def test_the_command_its_scope_and_its_strings_are_registered():
    names = {registered.name for registered in load_runtime_commands()}
    assert "hashibackup" in names
    assert scope_spec("hashibackup").scope == SCOPE_GLOBAL

    for locale in ui_language.SUPPORTED_LOCALES:
        assert ui_language.tr("hashibackup.menu_intro", locale=locale) != "hashibackup.menu_intro"
        assert ui_language.tr("panel.action.hashibackup.global_pack", locale=locale) != (
            "panel.action.hashibackup.global_pack"
        )
