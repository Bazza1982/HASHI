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


def _record(
    job_id: str,
    state: str,
    *,
    minutes_ago: int = 5,
    duration: int = 90,
    code=None,
    agent: str = "may",
):
    created = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return SimpleNamespace(
        job_id=job_id,
        state=state,
        agent=agent,
        command={"display": f"pytest run {job_id}"},
        created_at=created.isoformat(),
        updated_at=(created + timedelta(seconds=duration)).isoformat(),
        returncode=code,
        error=None,
    )


class _Manager:
    """Mirrors the real store: one shared table, filtered by Agent on request."""

    def __init__(self, records):
        self.records = list(records)
        self.cancelled: list[str] = []
        self.tailed: list[str] = []
        self.list_calls: list[dict] = []

    async def list(self, agent=None, states=None, limit=50):
        self.list_calls.append({"agent": agent, "states": states, "limit": limit})
        records = [
            record
            for record in self.records
            if (agent is None or record.agent == agent)
            and (states is None or record.state in states)
        ]
        # The real store orders by created_at DESC before it truncates.
        records.sort(key=lambda record: str(record.created_at), reverse=True)
        return records[:limit]

    async def get(self, job_id):
        return next((record for record in self.records if record.job_id == job_id), None)

    async def tail(self, job_id, lines=80):
        if not any(record.job_id == job_id for record in self.records):
            raise KeyError(job_id)
        self.tailed.append(job_id)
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


def _callback_update(data: str, edited: list[str]):
    def _query():
        async def answer():
            return None

        async def edit_message_text(text, **kwargs):
            edited.append(text)

        return SimpleNamespace(data=data, answer=answer, edit_message_text=edit_message_text)

    return SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=42),
        callback_query=_query(),
    )


def _button_job_ids(markup) -> set[str]:
    ids = set()
    for row in markup.inline_keyboard:
        for button in row:
            _action, _kind, job_id = str(button.callback_data).split(":", 2)
            ids.add(job_id)
    return ids


@pytest.mark.asyncio
async def test_board_reads_only_the_current_agents_jobs():
    """One instance hosts several Agents; their jobs share one store."""

    manager = _Manager(
        [_record("job-mine", "running", agent="may"), _record("job-theirs", "running", agent="zoe")]
    )
    runtime, replies = _runtime(manager)

    await bg_command_module.bg_command(runtime, _update(), SimpleNamespace(args=[]))

    text, kwargs = replies[0]
    assert "job-mine" in text
    assert "job-theirs" not in text
    assert "job-theirs" not in _button_job_ids(kwargs["reply_markup"])
    assert [call["agent"] for call in manager.list_calls] == ["may", "may"], (
        "the board must ask for one Agent, once per group"
    )


@pytest.mark.asyncio
async def test_board_actions_refuse_another_agents_job():
    manager = _Manager([_record("job-theirs", "running", agent="zoe")])
    runtime, _replies = _runtime(manager)
    edited: list[str] = []

    await bg_command_module.bg_callback(runtime, _callback_update("bg:tail:job-theirs", edited), SimpleNamespace())
    assert "not found" in edited[-1].casefold()
    assert manager.tailed == [], "another Agent's log must not be readable"

    await bg_command_module.bg_callback(runtime, _callback_update("bg:job:job-theirs", edited), SimpleNamespace())
    assert "not found" in edited[-1].casefold()

    await bg_command_module.bg_callback(
        runtime, _callback_update("bg:cancelled:job-theirs", edited), SimpleNamespace()
    )
    assert "not found" in edited[-1].casefold()
    assert manager.cancelled == [], "another Agent's job must not be cancelled"


@pytest.mark.asyncio
async def test_board_buttons_cover_exactly_the_jobs_the_board_shows():
    """An older running job must keep its buttons, not lose them to finished ones."""

    records = [
        _record(f"job-done-{index}", "succeeded", minutes_ago=index + 1, code=0) for index in range(8)
    ]
    records.append(_record("job-old-running", "running", minutes_ago=120))
    manager = _Manager(records)
    runtime, replies = _runtime(manager)

    await bg_command_module.bg_command(runtime, _update(), SimpleNamespace(args=[]))

    text, kwargs = replies[0]
    button_ids = _button_job_ids(kwargs["reply_markup"])
    assert "job-old-running" in text
    assert "job-old-running" in button_ids, "a running job must keep its actions"
    assert "bg:cancel:job-old-running" in {
        str(button.callback_data) for row in kwargs["reply_markup"].inline_keyboard for button in row
    }
    # Every button belongs to a job the board actually prints, and vice versa.
    shown = {job_id for job_id in button_ids if job_id in text}
    assert shown == button_ids
    for job_id in button_ids:
        assert job_id in text
    assert "job-done-7" not in button_ids, "a finished job beyond the shown five has no buttons"
    assert "job-done-7" not in text


@pytest.mark.asyncio
async def test_every_printed_job_keeps_its_actions_past_the_old_eight_slot_cut():
    """4 running + 5 finished used to print 9 jobs but button only 8.

    The buttons were sliced from a different range than the text, so the last
    task on the board -- often a just-finished or still-running one -- had no
    Tail and no Refresh at all.
    """

    records = [_record(f"job-run-{index}", "running", minutes_ago=index + 30) for index in range(4)]
    records += [
        _record(f"job-done-{index}", "succeeded", minutes_ago=index + 1, code=0) for index in range(5)
    ]
    manager = _Manager(records)
    runtime, replies = _runtime(manager)

    await bg_command_module.bg_command(runtime, _update(), SimpleNamespace(args=[]))

    text, kwargs = replies[0]
    markup = kwargs["reply_markup"]
    assert markup is not None
    printed = {record.job_id for record in records}
    assert all(job_id in text for job_id in printed), "the whole visible list must be printed"
    tail_ids = {
        str(button.callback_data).split(":", 2)[2]
        for row in markup.inline_keyboard
        for button in row
        if str(button.callback_data).startswith("bg:tail:")
    }
    refresh_ids = {
        str(button.callback_data).split(":", 2)[2]
        for row in markup.inline_keyboard
        for button in row
        if str(button.callback_data).startswith("bg:job:")
    }
    assert tail_ids == printed, "every printed job needs a Tail button"
    assert refresh_ids == printed, "every printed job needs a Refresh button"


@pytest.mark.asyncio
async def test_a_long_history_of_finished_jobs_cannot_hide_a_running_one():
    """Twenty newer finished rows used to saturate the single 20-row window."""

    records = [
        _record(f"job-done-{index}", "succeeded", minutes_ago=index + 1, code=0) for index in range(24)
    ]
    records.append(_record("job-still-running", "running", minutes_ago=900))
    manager = _Manager(records)
    runtime, replies = _runtime(manager)

    await bg_command_module.bg_command(runtime, _update(), SimpleNamespace(args=[]))

    text, kwargs = replies[0]
    running_section = text.split("RECENTLY FINISHED")[0]
    assert "job-still-running" in running_section, "an old running job must still be listed as running"
    assert "Nothing is running" not in text
    button_ids = _button_job_ids(kwargs["reply_markup"])
    assert "job-still-running" in button_ids
    # The running group asks the store directly instead of sharing one window.
    assert any(call["states"] is not None for call in manager.list_calls)


class _RacingManager(_Manager):
    """The job store answering the two board reads: running, then finished.

    The board asks for running and for finished jobs separately, so a job that
    completes in between is seen twice -- running in the first snapshot and
    succeeded in the second.
    """

    async def list(self, agent=None, states=None, limit=50):
        self.list_calls.append({"agent": agent, "states": states, "limit": limit})
        if states is not None and "running" in states:
            return [_record("job-racing", "running", minutes_ago=3)]
        if states is not None and "succeeded" in states:
            return [_record("job-racing", "succeeded", minutes_ago=3, code=0)]
        return []


@pytest.mark.asyncio
async def test_a_job_finishing_between_the_two_reads_is_listed_once():
    """The job completed mid-board; it must not fill both sections.

    Reading running and finished jobs separately means a job can move between
    the two snapshots.  Rendering both snapshots as-is printed the same task
    twice, with two Tail buttons and a Cancel button on a job that was already
    done.
    """

    manager = _RacingManager([])
    runtime, replies = _runtime(manager)

    await bg_command_module.bg_command(runtime, _update(), SimpleNamespace(args=[]))

    text, kwargs = replies[0]
    assert text.count("<code>job-racing</code>") == 1, "one job, one row"
    running_section = text.split("RECENTLY FINISHED")[0]
    assert "job-racing" not in running_section, "the later snapshot says it finished"
    assert "Nothing is running" in running_section
    markup = kwargs["reply_markup"]
    tail_ids = [
        str(button.callback_data).split(":", 2)[2]
        for row in markup.inline_keyboard
        for button in row
        if str(button.callback_data).startswith("bg:tail:")
    ]
    assert tail_ids == ["job-racing"], "exactly one Tail button for the job"
    cancel_ids = [
        str(button.callback_data).split(":", 2)[2]
        for row in markup.inline_keyboard
        for button in row
        if str(button.callback_data).startswith("bg:cancel:")
    ]
    assert cancel_ids == [], "a finished job must not offer Cancel"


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
