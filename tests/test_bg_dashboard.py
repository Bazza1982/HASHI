"""Targeted regression: /bg opens a usable board instead of a wall of text.

The command used to answer a bare /bg with a help screen and require the user to
copy long job ids.  It now renders the current Agent's jobs with per-job actions.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from orchestrator.commands import bg as bg_command_module
from orchestrator.slash_command_audit import SlashCommandAuditSession
from orchestrator import admin_local_testing


def _record(job_id: str, state: str, *, minutes_ago: int = 5, duration: int = 90, code=None):
    created = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return SimpleNamespace(
        job_id=job_id,
        state=state,
        command={"display": f"pytest run {job_id}"},
        created_at=created.isoformat(),
        updated_at=(created + timedelta(seconds=duration)).isoformat(),
        returncode=code,
        error=None,
    )


class _Manager:
    def __init__(self, records):
        self.records = list(records)
        self.cancelled: list[str] = []

    async def list(self, limit=20):
        return self.records[:limit]

    async def get(self, job_id):
        return next((record for record in self.records if record.job_id == job_id), None)

    async def tail(self, job_id, lines=80):
        if not any(record.job_id == job_id for record in self.records):
            raise KeyError(job_id)
        return "line one\nline two"

    async def cancel(self, job_id):
        record = await self.get(job_id)
        if record is None:
            raise KeyError(job_id)
        self.cancelled.append(job_id)
        record.state = "cancelled"
        return record


def _runtime(manager):
    replies: list[tuple[str, dict]] = []

    async def reply_text(_update, text, **kwargs):
        replies.append((text, kwargs))

    runtime = SimpleNamespace(
        name="may",
        workspace_dir=None,
        global_config=SimpleNamespace(authorized_id=1),
        queue=None,
        background_job_manager=manager,
        _reply_text=reply_text,
        _is_authorized_user=lambda user_id: user_id == 1,
    )
    return runtime, replies


def _update():
    message = SimpleNamespace(text="/bg", message_id=1)
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=42),
        effective_message=message,
        message=message,
    )


@pytest.mark.asyncio
async def test_bare_bg_renders_a_board_with_run_and_recent_sections():
    manager = _Manager(
        [_record("job-running", "running"), _record("job-done", "succeeded", code=0)]
    )
    runtime, replies = _runtime(manager)

    await bg_command_module.bg_command(runtime, _update(), SimpleNamespace(args=[]))

    text, kwargs = replies[0]
    assert "RUNNING NOW" in text
    assert "RECENTLY FINISHED" in text
    assert "job-running" in text and "job-done" in text
    assert "1m 30s" in text  # finished duration
    markup = kwargs.get("reply_markup")
    assert markup is not None
    buttons = [button.callback_data for row in markup.inline_keyboard for button in row]
    assert "bg:tail:job-running" in buttons
    assert "bg:job:job-running" in buttons
    assert "bg:cancel:job-running" in buttons
    # A finished job offers no cancel button.
    assert "bg:cancel:job-done" not in buttons


@pytest.mark.asyncio
async def test_bare_bg_still_says_when_nothing_is_running():
    runtime, replies = _runtime(_Manager([]))

    await bg_command_module.bg_command(runtime, _update(), SimpleNamespace(args=[]))

    text, _kwargs = replies[0]
    assert "Nothing is running" in text
    assert "No finished jobs" in text


def test_bg_routing_keeps_the_task_and_the_typed_subcommands_apart():
    update = _update()

    assert bg_command_module._split_action(
        update, ["summarise", "the", "logs"]
    ) == ("run", "summarise the logs")
    assert bg_command_module._split_action(update, []) == ("dashboard", "")
    assert bg_command_module._split_action(update, ["help"]) == ("help", "")
    assert bg_command_module._split_action(update, ["tail", "job-1"]) == ("tail", "job-1")
    assert bg_command_module._split_action(update, ["cancel", "job-1"]) == ("cancel", "job-1")


@pytest.mark.asyncio
async def test_bg_help_still_lists_the_typed_forms():
    runtime, replies = _runtime(_Manager([]))

    await bg_command_module.bg_command(runtime, _update(), SimpleNamespace(args=["help"]))

    text, _kwargs = replies[0]
    assert "/bg status" in text
    assert "/bg tail" in text
    assert "/bg cancel" in text


@pytest.mark.asyncio
async def test_board_buttons_tail_refresh_and_cancel():
    manager = _Manager([_record("job-1", "running")])
    runtime, replies = _runtime(manager)
    edited: list[str] = []

    def _query(data):
        async def answer():
            return None

        async def edit_message_text(text, **kwargs):
            edited.append(text)

        return SimpleNamespace(data=data, answer=answer, edit_message_text=edit_message_text)

    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=42),
        callback_query=_query("bg:tail:job-1"),
    )
    await bg_command_module.bg_callback(runtime, update, SimpleNamespace())
    assert "line one" in edited[-1]

    update.callback_query = _query("bg:refresh")
    await bg_command_module.bg_callback(runtime, update, SimpleNamespace())
    assert "RUNNING NOW" in edited[-1]

    update.callback_query = _query("bg:cancel:job-1")
    await bg_command_module.bg_callback(runtime, update, SimpleNamespace())
    assert "Cancel this background job" in edited[-1]
    assert manager.cancelled == [], "cancel asks before acting"

    update.callback_query = _query("bg:cancelled:job-1")
    await bg_command_module.bg_callback(runtime, update, SimpleNamespace())
    assert manager.cancelled == ["job-1"]


def test_audit_path_is_none_for_a_runtime_without_workspace_or_identity():
    bare = SimpleNamespace(global_config=SimpleNamespace(bridge_home="C:/bridge"))
    assert admin_local_testing._runtime_audit_path(bare) is None

    named = SimpleNamespace(
        name="may", global_config=SimpleNamespace(bridge_home="C:/bridge")
    )
    resolved = admin_local_testing._runtime_audit_path(named)
    assert resolved is not None
    assert resolved.name == "slash_command_audit.jsonl"
    assert "may" in resolved.parts


def test_no_audit_file_is_written_when_a_runtime_has_no_truthful_location(tmp_path):
    before = set(tmp_path.rglob("*"))
    session = SlashCommandAuditSession(
        audit_path=None,
        agent="unknown",
        command_name="bg",
        args=[],
        source_channel="pytest",
        handler_kind="native",
    )
    session.finish()

    assert set(tmp_path.rglob("*")) == before
    assert not (tmp_path / "workspaces").exists()
# HASHI-Fingerprint: hfp_8959bb66d1014b3d82ea0c3a95f350f6
