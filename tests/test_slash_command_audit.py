from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from orchestrator.admin_local_testing import (
    execute_local_command,
    try_execute_slash_command_text,
)
from orchestrator.slash_command_audit import (
    SlashCommandAuditSession,
    active_slash_command_audit_session,
    append_audit_record,
    build_audit_record,
    default_audit_path,
    looks_like_slash_command,
    parse_inline_callback_command,
    parse_slash_command_text,
    redact_args,
    split_slash_command_words,
)


def _read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_redact_args_masks_sensitive_commands():
    assert redact_args("notepad", ["show", "secret"]) == ["[redacted]"]
    assert redact_args("status", ["full"]) == ["full"]


def test_redact_args_masks_secret_patterns_and_truncates():
    long_arg = "token=abc123 " + ("x" * 300)
    redacted = redact_args("status", [long_arg])[0]
    assert "token=[redacted]" in redacted
    assert redacted.endswith("...[truncated]")


def test_build_audit_record_has_stable_schema():
    record = build_audit_record(
        agent="nana",
        command_name="status",
        args=["full"],
        source_channel="telegram",
        handler_kind="native",
        status="success",
        duration_ms=12,
        actor_id=1,
        chat_id=2,
    )
    for key in (
        "ts",
        "agent",
        "command_name",
        "args_redacted",
        "source_channel",
        "handler_kind",
        "status",
        "duration_ms",
        "actor_id",
        "chat_id",
        "error",
        "blocked_reason",
        "side_effects",
    ):
        assert key in record


def test_append_audit_record_is_json_parseable(tmp_path):
    path = tmp_path / "audit.jsonl"
    append_audit_record(path, build_audit_record(
        agent="nana",
        command_name="help",
        source_channel="workbench_api",
        handler_kind="native",
        status="success",
        duration_ms=1,
    ))
    rows = _read_jsonl(path)
    assert len(rows) == 1
    assert rows[0]["command_name"] == "help"


def test_concurrent_appends_do_not_corrupt_jsonl(tmp_path):
    path = tmp_path / "audit.jsonl"

    def _write(i: int):
        append_audit_record(path, build_audit_record(
            agent="nana",
            command_name=f"cmd{i}",
            source_channel="workbench_api",
            handler_kind="native",
            status="success",
            duration_ms=i,
        ))

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_write, range(20)))

    rows = _read_jsonl(path)
    assert len(rows) == 20
    assert len({row["command_name"] for row in rows}) == 20


def test_session_records_denied_blocked_and_failed(tmp_path):
    path = tmp_path / "audit.jsonl"

    denied = SlashCommandAuditSession(
        audit_path=path,
        agent="nana",
        command_name="status",
        args=[],
        source_channel="telegram",
        handler_kind="native",
        actor_id=9,
        chat_id=10,
    )
    denied.deny("unauthorized")
    denied.finish()

    blocked = SlashCommandAuditSession(
        audit_path=path,
        agent="nana",
        command_name="backend",
        args=["grok-cli"],
        source_channel="telegram",
        handler_kind="native",
    )
    blocked.block("command_disabled")
    blocked.finish()

    failed = SlashCommandAuditSession(
        audit_path=path,
        agent="nana",
        command_name="queue",
        args=["clear"],
        source_channel="workbench_api",
        handler_kind="registry",
    )
    failed.fail(RuntimeError("boom"))
    failed.finish()

    rows = _read_jsonl(path)
    assert [row["status"] for row in rows] == ["denied", "blocked", "failed"]
    assert rows[0]["blocked_reason"] == "unauthorized"
    assert rows[1]["blocked_reason"] == "command_disabled"
    assert rows[2]["error"] == "boom"


class _Runtime:
    def __init__(self, tmp_path):
        self.name = "nana"
        self.workspace_dir = tmp_path
        self.global_config = SimpleNamespace(authorized_id=42)

    async def cmd_status(self, update, context):
        await update.message.reply_text("status ok")


@pytest.mark.asyncio
async def test_execute_local_command_writes_success_audit(tmp_path):
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
    from orchestrator.runtime_version import _send

    class _LongRuntime(_Runtime):
        send_long_message = FlexibleAgentRuntime.send_long_message

        async def cmd_status(self, update, context):
            await _send(self, update, "<b>version facts</b>" + "x" * 5000)

    runtime = _LongRuntime(tmp_path)
    result = await execute_local_command(runtime, "/status", chat_id=99)
    assert result["ok"] is True
    assert [m["text"] for m in result["messages"]] == ["<b>version facts</b>" + "x" * 5000]
    rows = _read_jsonl(default_audit_path(tmp_path))
    assert len(rows) == 1
    assert rows[0]["status"] == "success"
    assert rows[0]["source_channel"] == "workbench_api"
    assert rows[0]["command_name"] == "status"
    assert rows[0]["chat_id"] == 99


@pytest.mark.asyncio
async def test_execute_local_command_honors_tui_locale_metadata(tmp_path):
    from orchestrator import ui_language

    class _LocaleRuntime(_Runtime):
        async def cmd_status(self, update, context):
            await update.message.reply_text(ui_language.current_locale())

    result = await execute_local_command(
        _LocaleRuntime(tmp_path),
        "/status",
        chat_id=99,
        source_channel="tui",
        session_metadata={"ui_locale": "zh-CN"},
    )

    assert result["messages"][0]["text"] == "zh-CN"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("voice_outcome", "expected_effect"),
    [
        (True, "voice_reply_sent"),
        (None, "voice_reply_delivery_unknown"),
    ],
)
async def test_execute_local_say_audits_voice_side_effect(
    tmp_path, voice_outcome, expected_effect
):
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime

    class _SayRuntime(_Runtime):
        cmd_say = FlexibleAgentRuntime.cmd_say

        def _is_authorized_user(self, user_id):
            return user_id == self.global_config.authorized_id

        def _load_recent_visible_assistant_texts(self, update, *, limit):
            assert limit == 1
            return ["last delivered reply"]

        async def _send_voice_reply_result(self, *args, **kwargs):
            from orchestrator.voice_reply_result import VoiceReplyResult
            return VoiceReplyResult(voice_outcome)

        async def _reply_text(self, update, text):
            await update.message.reply_text(text)

    runtime = _SayRuntime(tmp_path)
    result = await execute_local_command(runtime, "/say", chat_id=99)

    assert result["ok"] is True
    rows = _read_jsonl(default_audit_path(tmp_path))
    assert rows[0]["side_effects"] == [expected_effect]
    if voice_outcome is None:
        assert result["messages"]


@pytest.mark.asyncio
async def test_execute_local_command_writes_authorized_restart_audit(tmp_path):
    class _RestartRuntime(_Runtime):
        async def cmd_restart(self, update, context):
            await update.message.reply_text("restart accepted")

    runtime = _RestartRuntime(tmp_path)
    result = await execute_local_command(runtime, "/restart", chat_id=99)
    assert result["ok"] is True
    rows = _read_jsonl(default_audit_path(tmp_path))
    assert rows[0]["status"] == "success"
    assert rows[0]["source_channel"] == "workbench_api"


@pytest.mark.asyncio
async def test_execute_local_command_writes_failed_unknown_audit(tmp_path):
    runtime = _Runtime(tmp_path)
    result = await execute_local_command(runtime, "/definitely_missing_command", chat_id=99)
    assert result["ok"] is False
    rows = _read_jsonl(default_audit_path(tmp_path))
    assert rows[0]["status"] == "failed"
    assert "unknown command" in (rows[0]["error"] or "")

def test_looks_like_and_parse_slash_command_text():
    assert looks_like_slash_command("/status full") is True
    assert looks_like_slash_command("hello") is False
    assert looks_like_slash_command("/") is False
    assert parse_slash_command_text("/status full") == ("status", ["full"])
    assert parse_slash_command_text("/help@botname") == ("help", [])


def test_parse_slash_command_text_preserves_windows_paths():
    assert parse_slash_command_text(
        "/workzone 2 C:\\Users\\Example\\Projects\\HASHI4"
    ) == ("workzone", ["2", "C:\\Users\\Example\\Projects\\HASHI4"])
    assert parse_slash_command_text(
        "/worzone 2 C:\\Users\\Example\\Projects\\HASHI4"
    ) == ("worzone", ["2", "C:\\Users\\Example\\Projects\\HASHI4"])


def test_parse_sys_command_text_keeps_prompt_as_one_lossless_argument():
    prompt = (
        '  indented first line\n\nsecond\tline with "quotes", '
        'C:\\Temp\\rule and  repeated spaces  '
    )
    command, arguments = parse_slash_command_text(f"/sys 3 save {prompt}")

    assert command == "sys"
    assert arguments == ["3", "save", prompt]
    assert len(parse_slash_command_text(
        "/sys 4 save " + " ".join(f"word-{index}" for index in range(200))
    )[1]) == 3


@pytest.mark.asyncio
async def test_local_command_propagates_typed_handler_failure(tmp_path):
    class _TypedFailureRuntime(_Runtime):
        async def cmd_status(self, update, context):
            await update.message.reply_text("Actionable failure")
            return {
                "ok": False,
                "error_code": "typed_failure",
                "error_message": "Actionable failure",
                "request_outcome": "rejected",
            }

    result = await execute_local_command(_TypedFailureRuntime(tmp_path), "/status")

    assert result["ok"] is False
    assert result["error_code"] == "typed_failure"
    assert result["error_message"] == "Actionable failure"
    assert result["messages"][0]["text"] == "Actionable failure"


def test_split_slash_command_words_unified_non_posix():
    assert split_slash_command_words(
        "workzone 2 C:\\Users\\Example\\Projects\\HASHI4"
    ) == ["workzone", "2", "C:\\Users\\Example\\Projects\\HASHI4"]
    assert split_slash_command_words(
        "workzone 2 C:\\Users\\Example\\Projects\\HASHI4" + "\\"
    ) == ["workzone", "2", "C:\\Users\\Example\\Projects\\HASHI4\\"]
    assert split_slash_command_words('say "hello world"') == ["say", "hello world"]
    assert split_slash_command_words("say 'hello world'") == ["say", "hello world"]
    assert split_slash_command_words("say hello world") == ["say", "hello", "world"]
    assert split_slash_command_words("status") == ["status"]
    assert split_slash_command_words("") == []
    assert split_slash_command_words(
        "debug C:\\Users\\Example\\Projects\\HASHI3\\logs\\audit.jsonl"
    ) == ["debug", "C:\\Users\\Example\\Projects\\HASHI3\\logs\\audit.jsonl"]


def test_parse_inline_callback_command():
    assert parse_inline_callback_command("tgl:reboot:min") == ("tgl:reboot", ["min"])
    assert parse_inline_callback_command("model:gpt-4") == ("model", ["gpt-4"])
    assert parse_inline_callback_command("") == ("callback", [])


@pytest.mark.asyncio
async def test_try_execute_slash_command_text_dispatches_and_audits(tmp_path):
    runtime = _Runtime(tmp_path)
    result = await try_execute_slash_command_text(runtime, "/status", source_channel="api_chat", chat_id=7)
    assert result is not None
    assert result["ok"] is True
    rows = _read_jsonl(default_audit_path(tmp_path))
    assert rows[0]["source_channel"] == "api_chat"
    assert rows[0]["command_name"] == "status"


@pytest.mark.asyncio
async def test_try_execute_slash_command_text_returns_none_for_non_slash(tmp_path):
    runtime = _Runtime(tmp_path)
    assert await try_execute_slash_command_text(runtime, "hello") is None


@pytest.mark.asyncio
async def test_try_execute_slash_command_text_returns_none_for_unknown(tmp_path):
    runtime = _Runtime(tmp_path)
    assert await try_execute_slash_command_text(runtime, "/definitely_missing_command") is None


@pytest.mark.asyncio
async def test_wrap_callback_audits_telegram_callback(tmp_path):
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime

    class _MiniRuntime:
        name = "nana"
        workspace_dir = tmp_path
        global_config = SimpleNamespace(authorized_id=42)

        def _is_authorized_user(self, user_id):
            return user_id == 42

    runtime = _MiniRuntime()
    calls = []

    async def handler(update, context):
        calls.append(update.callback_query.data)

    wrapped = FlexibleAgentRuntime._wrap_callback(runtime, "callback_toggle", handler)
    query = SimpleNamespace(
        id="telegram-callback-opaque-id",
        data="tgl:verbose:on",
        from_user=SimpleNamespace(id=42),
        message=SimpleNamespace(chat=SimpleNamespace(id=99)),
        answer=lambda: None,
    )
    update = SimpleNamespace(callback_query=query)
    await wrapped(update, SimpleNamespace())
    await wrapped(update, SimpleNamespace())

    assert calls == ["tgl:verbose:on"]
    rows = _read_jsonl(default_audit_path(tmp_path))
    assert len(rows) == 2
    assert rows[0]["source_channel"] == "telegram_callback"
    assert rows[0]["command_name"] == "tgl:verbose"
    assert rows[0]["args_redacted"] == ["on"]
    assert rows[0]["status"] == "success"
    assert rows[1]["status"] == "blocked"
    from orchestrator import runtime_session

    store = runtime_session.ensure_store(runtime)
    session = runtime_session.current_session_for_update(runtime, update)
    events = store.events(
        session["session_id"], owner_id=runtime_session.owner_id(runtime)
    )
    command_events = [
        event for event in events if event["kind"] == "frontend.command_result"
    ]
    assert len(command_events) == 1


@pytest.mark.asyncio
async def test_concurrent_telegram_commands_keep_audit_side_effects_isolated(
    tmp_path, monkeypatch
):
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime

    class _ConcurrentRuntime:
        name = "nana"
        workspace_dir = tmp_path
        global_config = SimpleNamespace(authorized_id=42)

        def _is_authorized_user(self, user_id):
            return user_id == 42

        def _record_active_chat(self, update):
            return None

        def _is_command_allowed(self, command):
            return True

    async def allow_channel(self, update, *, source_channel):
        return True

    monkeypatch.setattr(
        FlexibleAgentRuntime,
        "_telegram_channel_allowed",
        allow_channel,
    )
    runtime = _ConcurrentRuntime()
    first_entered = asyncio.Event()
    second_entered = asyncio.Event()

    async def first_handler(update, context):
        first_entered.set()
        await second_entered.wait()
        active_slash_command_audit_session().add_side_effect("first_effect")

    async def second_handler(update, context):
        await first_entered.wait()
        second_entered.set()
        await asyncio.sleep(0)
        active_slash_command_audit_session().add_side_effect("second_effect")

    def update(chat_id):
        message = SimpleNamespace(
            message_id=2000 + chat_id, text="/test",
            date=datetime.now(timezone.utc),
        )
        return SimpleNamespace(
            update_id=1000 + chat_id,
            effective_user=SimpleNamespace(id=42),
            effective_chat=SimpleNamespace(id=chat_id),
            effective_message=message,
            message=message,
            callback_query=None,
        )

    wrapped_first = FlexibleAgentRuntime._wrap_cmd(runtime, "first", first_handler)
    wrapped_second = FlexibleAgentRuntime._wrap_cmd(runtime, "second", second_handler)
    await asyncio.gather(
        wrapped_first(update(1), SimpleNamespace(args=[])),
        wrapped_second(update(2), SimpleNamespace(args=[])),
    )

    rows = {
        row["command_name"]: row
        for row in _read_jsonl(default_audit_path(tmp_path))
    }
    assert rows["first"]["side_effects"] == ["first_effect"]
    assert rows["second"]["side_effects"] == ["second_effect"]
    assert active_slash_command_audit_session() is None


@pytest.mark.asyncio
async def test_native_telegram_command_is_durably_admitted_and_replay_safe(
    tmp_path, monkeypatch
):
    from orchestrator import runtime_session
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime

    class _TelegramRuntime:
        name = "nana"
        workspace_dir = tmp_path
        global_config = SimpleNamespace(authorized_id=42, instance_id="HASHI1")

        def _is_authorized_user(self, user_id):
            return user_id == 42

        def _record_active_chat(self, _update):
            return None

        def _is_command_allowed(self, _command):
            return True

    async def allow_channel(self, _update, *, source_channel):
        return source_channel == "telegram"

    monkeypatch.setattr(FlexibleAgentRuntime, "_telegram_channel_allowed", allow_channel)
    runtime = _TelegramRuntime()
    calls = []

    async def handler(_update, context):
        calls.append(list(context.args))

    message = SimpleNamespace(
        message_id=321,
        text='/sys 1 save first\n  second "quoted"',
        date=datetime.now(timezone.utc),
    )
    update = SimpleNamespace(
        update_id=654321,
        effective_user=SimpleNamespace(id=42),
        effective_chat=SimpleNamespace(id=99),
        effective_message=message,
        message=message,
        callback_query=None,
    )
    wrapped = FlexibleAgentRuntime._wrap_cmd(runtime, "sys", handler)

    mangled_args = ["1", "save", "first", "second", "quoted"]
    await wrapped(update, SimpleNamespace(args=mangled_args))
    await wrapped(update, SimpleNamespace(args=mangled_args))
    from orchestrator.session_store import IdempotencyConflict

    message.text = "/sys 2 on"
    with pytest.raises(IdempotencyConflict):
        await wrapped(update, SimpleNamespace(args=["2", "on"]))

    assert calls == [["1", "save", 'first\n  second "quoted"']]
    store = runtime_session.ensure_store(runtime)
    session = runtime_session.current_session_for_update(runtime, update)
    owner = runtime_session.owner_id(runtime)
    events = store.events(session["session_id"], owner_id=owner)
    command_events = [event for event in events if event["kind"] == "frontend.command_result"]
    assert len(command_events) == 1
    invocation = command_events[0]["detail"]["command_invocation"]
    assert invocation["connector_id"] == "telegram"
    assert invocation["command"] == "sys"
    assert invocation["arguments"] == ["[redacted]"]


@pytest.mark.asyncio
async def test_native_telegram_pending_command_is_not_reexecuted_after_unknown_commit(
    tmp_path, monkeypatch
):
    from orchestrator import runtime_session
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime

    class _TelegramRuntime:
        name = "nana"
        workspace_dir = tmp_path
        global_config = SimpleNamespace(authorized_id=42, instance_id="HASHI1")

        def _is_authorized_user(self, user_id):
            return user_id == 42

        def _record_active_chat(self, _update):
            return None

        def _is_command_allowed(self, _command):
            return True

    async def allow_channel(self, _update, *, source_channel):
        return source_channel == "telegram"

    monkeypatch.setattr(FlexibleAgentRuntime, "_telegram_channel_allowed", allow_channel)
    runtime = _TelegramRuntime()
    calls = []

    async def handler(_update, _context):
        calls.append("executed")

    message = SimpleNamespace(
        message_id=322, text="/sys 1 on", date=datetime.now(timezone.utc)
    )
    update = SimpleNamespace(
        update_id=654322,
        effective_user=SimpleNamespace(id=42),
        effective_chat=SimpleNamespace(id=99),
        effective_message=message,
        message=message,
        callback_query=None,
    )
    wrapped = FlexibleAgentRuntime._wrap_cmd(runtime, "sys", handler)
    store = runtime_session.ensure_store(runtime)
    complete = store.complete_frontend_command_invocation

    def fail_completion(**_kwargs):
        raise RuntimeError("completion durability is unknown")

    monkeypatch.setattr(store, "complete_frontend_command_invocation", fail_completion)
    with pytest.raises(RuntimeError, match="completion durability is unknown"):
        await wrapped(update, SimpleNamespace(args=["1", "on"]))

    monkeypatch.setattr(store, "complete_frontend_command_invocation", complete)
    await wrapped(update, SimpleNamespace(args=["1", "on"]))

    assert calls == ["executed"]
    session = runtime_session.current_session_for_update(runtime, update)
    events = store.events(
        session["session_id"], owner_id=runtime_session.owner_id(runtime)
    )
    assert not [event for event in events if event["kind"] == "frontend.command_result"]


class _PolicyRuntime(_Runtime):
    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self._disabled_commands = {"status"}

    def _is_command_allowed(self, cmd: str) -> bool:
        return (cmd or "").lstrip("/").lower() not in self._disabled_commands


@pytest.mark.asyncio
async def test_try_execute_slash_command_text_blocks_disabled_command(tmp_path):
    runtime = _PolicyRuntime(tmp_path)
    calls = []

    async def tracked_status(update, context):
        calls.append("executed")

    runtime.cmd_status = tracked_status
    result = await try_execute_slash_command_text(runtime, "/status", source_channel="api_chat", chat_id=7)
    assert result is not None
    assert result["ok"] is False
    assert result["command"] == "status"
    assert calls == []
    rows = _read_jsonl(default_audit_path(tmp_path))
    assert len(rows) == 1
    assert rows[0]["status"] == "blocked"
    assert rows[0]["blocked_reason"] == "command_disabled"
    assert rows[0]["source_channel"] == "api_chat"


@pytest.mark.asyncio
async def test_try_execute_slash_command_text_blocks_disabled_whatsapp_forwarded(tmp_path):
    runtime = _PolicyRuntime(tmp_path)
    calls = []

    async def tracked_status(update, context):
        calls.append("executed")

    runtime.cmd_status = tracked_status
    result = await try_execute_slash_command_text(
        runtime,
        "/status",
        source_channel="whatsapp_forwarded",
        chat_id="wa-chat-1",
    )
    assert result is not None
    assert result["ok"] is False
    assert calls == []
    rows = _read_jsonl(default_audit_path(tmp_path))
    assert rows[0]["source_channel"] == "whatsapp_forwarded"
    assert rows[0]["status"] == "blocked"


@pytest.mark.asyncio
async def test_try_execute_slash_command_text_normalizes_bot_suffix(tmp_path):
    runtime = _Runtime(tmp_path)

    async def cmd_help(update, context):
        await update.message.reply_text("help ok")

    runtime.cmd_help = cmd_help
    result = await try_execute_slash_command_text(runtime, "/help@botname", source_channel="api_chat")
    assert result is not None
    assert result["ok"] is True
    assert result["command"] == "help"
    rows = _read_jsonl(default_audit_path(tmp_path))
    assert rows[0]["command_name"] == "help"


@pytest.mark.asyncio
async def test_telegram_command_handler_failure_outcome_persisted_as_failed(tmp_path, monkeypatch):
    from orchestrator import runtime_session
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime

    class _TelegramRuntime:
        name = "nana"
        workspace_dir = tmp_path
        global_config = SimpleNamespace(authorized_id=42, instance_id="HASHI1")

        def _is_authorized_user(self, user_id):
            return user_id == 42

        def _record_active_chat(self, _update):
            return None

        def _is_command_allowed(self, _command):
            return True

        async def _reply_text(self, update, text, **kwargs):
            pass

    async def allow_channel(self, _update, *, source_channel):
        return True

    monkeypatch.setattr(FlexibleAgentRuntime, "_telegram_channel_allowed", allow_channel)
    runtime = _TelegramRuntime()

    async def failing_handler(_update, _context):
        return {"ok": False, "error_code": "deliberate_rejection"}

    message = SimpleNamespace(
        message_id=401, text="/status", date=datetime.now(timezone.utc)
    )
    update = SimpleNamespace(
        update_id=700401,
        effective_user=SimpleNamespace(id=42),
        effective_chat=SimpleNamespace(id=99),
        effective_message=message,
        message=message,
        callback_query=None,
    )
    wrapped = FlexibleAgentRuntime._wrap_cmd(runtime, "status", failing_handler)
    await wrapped(update, SimpleNamespace(args=[]))

    store = runtime_session.ensure_store(runtime)
    session = runtime_session.current_session_for_update(runtime, update)
    owner = runtime_session.owner_id(runtime)
    events = store.events(session["session_id"], owner_id=owner)
    cmd_events = [e for e in events if e["kind"] == "frontend.command_result"]
    assert len(cmd_events) == 1
    # Red test: old implementation always marked frontend.command_result as 'completed'
    # even when handler returned ok: False
    assert cmd_events[0]["status"] == "failed"
    assert cmd_events[0]["detail"]["result"]["ok"] is False
    assert cmd_events[0]["detail"]["result"]["error_code"] == "deliberate_rejection"


@pytest.mark.asyncio
async def test_telegram_command_policy_disabled_has_canonical_failed_result(tmp_path, monkeypatch):
    from orchestrator import runtime_session
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime

    replies = []

    class _TelegramRuntime:
        name = "nana"
        workspace_dir = tmp_path
        global_config = SimpleNamespace(authorized_id=42, instance_id="HASHI1")

        def _is_authorized_user(self, user_id):
            return user_id == 42

        def _record_active_chat(self, _update):
            return None

        def _is_command_allowed(self, cmd):
            return cmd != "reboot"

        async def _reply_text(self, update, text, **kwargs):
            replies.append(text)

    async def allow_channel(self, _update, *, source_channel):
        return True

    monkeypatch.setattr(FlexibleAgentRuntime, "_telegram_channel_allowed", allow_channel)
    runtime = _TelegramRuntime()
    calls = []

    async def reboot_handler(_update, _context):
        calls.append("executed")

    message = SimpleNamespace(
        message_id=402, text="/reboot", date=datetime.now(timezone.utc)
    )
    update = SimpleNamespace(
        update_id=700402,
        effective_user=SimpleNamespace(id=42),
        effective_chat=SimpleNamespace(id=99),
        effective_message=message,
        message=message,
        callback_query=None,
    )
    wrapped = FlexibleAgentRuntime._wrap_cmd(runtime, "reboot", reboot_handler)
    await wrapped(update, SimpleNamespace(args=[]))

    assert calls == []
    # Red test: old implementation returned early without reserving or persisting
    # a durable failed frontend.command_result event for policy-disabled commands
    store = runtime_session.ensure_store(runtime)
    session = runtime_session.current_session_for_update(runtime, update)
    owner = runtime_session.owner_id(runtime)
    events = store.events(session["session_id"], owner_id=owner)
    cmd_events = [e for e in events if e["kind"] == "frontend.command_result"]
    assert len(cmd_events) == 1
    assert cmd_events[0]["status"] == "failed"
    assert cmd_events[0]["detail"]["result"]["ok"] is False
    assert cmd_events[0]["detail"]["result"]["error_code"] == "command_disabled"
    assert len(replies) == 1


@pytest.mark.asyncio
async def test_telegram_callback_failure_outcome_persisted_as_failed(tmp_path, monkeypatch):
    from orchestrator import runtime_session
    from orchestrator import frontend_connector_registry
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime

    adapter_calls = []
    original_adapter = frontend_connector_registry.get_compatibility_adapter

    def tracked_adapter(adapter_id):
        adapter_calls.append(adapter_id)
        return original_adapter(adapter_id)

    monkeypatch.setattr(
        frontend_connector_registry,
        "get_compatibility_adapter",
        tracked_adapter,
    )

    class _TelegramRuntime:
        name = "nana"
        workspace_dir = tmp_path
        global_config = SimpleNamespace(authorized_id=42, instance_id="HASHI1")

        def _is_authorized_user(self, user_id):
            return user_id == 42

        def _is_command_allowed(self, _cmd):
            return True

    async def allow_channel(self, _update, *, source_channel):
        return True

    monkeypatch.setattr(FlexibleAgentRuntime, "_telegram_channel_allowed", allow_channel)
    runtime = _TelegramRuntime()

    async def failing_callback(_update, _context):
        return {"ok": False, "error_code": "callback_denied"}

    query = SimpleNamespace(
        id="cb-403",
        data="fallback:option1",
        from_user=SimpleNamespace(id=42),
        message=SimpleNamespace(chat=SimpleNamespace(id=99), chat_id=99),
    )
    update = SimpleNamespace(
        update_id=700403,
        callback_query=query,
        effective_user=SimpleNamespace(id=42),
        effective_chat=SimpleNamespace(id=99),
    )
    wrapped = FlexibleAgentRuntime._wrap_callback(runtime, "callback_fallback", failing_callback)
    await wrapped(update, SimpleNamespace())

    store = runtime_session.ensure_store(runtime)
    session = runtime_session.current_session_for_update(runtime, update)
    owner = runtime_session.owner_id(runtime)
    events = store.events(session["session_id"], owner_id=owner)
    cmd_events = [e for e in events if e["kind"] == "frontend.command_result"]
    assert len(cmd_events) == 1
    # Red test: old implementation always completed ticket with ok: True
    assert cmd_events[0]["status"] == "failed"
    assert cmd_events[0]["detail"]["result"]["ok"] is False
    assert cmd_events[0]["detail"]["result"]["error_code"] == "callback_denied"
    assert adapter_calls == ["telegram.native_callback"]


@pytest.mark.asyncio
async def test_telegram_connector_local_command_persists_canonical_failed_result(tmp_path, monkeypatch):
    from orchestrator import runtime_session, ui_language
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime

    replies = []

    class _TelegramRuntime:
        name = "nana"
        workspace_dir = tmp_path
        global_config = SimpleNamespace(authorized_id=42, instance_id="HASHI1")

        def _is_authorized_user(self, user_id):
            return user_id == 42

        def _record_active_chat(self, _update):
            return None

        def _is_command_allowed(self, _cmd):
            return True

        async def _reply_text(self, update, text, **kwargs):
            replies.append(text)

    async def allow_channel(self, _update, *, source_channel):
        return True

    monkeypatch.setattr(FlexibleAgentRuntime, "_telegram_channel_allowed", allow_channel)

    # Independent test double: the production registry no longer declares any
    # connector-local command (the retired /logo entry is gone), so the audit
    # rule is exercised with its own synthetic override instead of a real name.
    from orchestrator import frontend_connector_registry

    def _only_synthetic_is_connector_local(connector_id, *, kind, key):
        if key == "zlocalcmd":
            return {
                "kind": kind,
                "key": key,
                "route": "connector_local",
                "semantic": "synthetic_local_command",
                "reason": "test_double",
            }
        return None

    monkeypatch.setattr(
        frontend_connector_registry,
        "get_connector_customization",
        _only_synthetic_is_connector_local,
    )
    runtime = _TelegramRuntime()

    message = SimpleNamespace(
        message_id=404, text="/zlocalcmd", date=datetime.now(timezone.utc)
    )
    update = SimpleNamespace(
        update_id=700404,
        effective_user=SimpleNamespace(id=42),
        effective_chat=SimpleNamespace(id=99),
        effective_message=message,
        message=message,
        callback_query=None,
    )

    async def _never_dispatched(_update, _context):
        raise AssertionError("connector-local commands must be rejected before dispatch")

    wrapped = FlexibleAgentRuntime._wrap_cmd(runtime, "zlocalcmd", _never_dispatched)
    await wrapped(update, SimpleNamespace(args=[]))

    store = runtime_session.ensure_store(runtime)
    session = runtime_session.current_session_for_update(runtime, update)
    owner = runtime_session.owner_id(runtime)
    events = store.events(session["session_id"], owner_id=owner)
    cmd_events = [e for e in events if e["kind"] == "frontend.command_result"]
    assert len(cmd_events) == 1
    # Red test: old implementation marked event as completed with ok: True
    assert cmd_events[0]["status"] == "failed"
    assert cmd_events[0]["detail"]["result"]["ok"] is False
    assert cmd_events[0]["detail"]["result"]["error_code"] == "connector_local_command"
    assert len(replies) == 1
    assert replies[0] == ui_language.tr(
        "runtime.connector_local_unsupported",
        command="zlocalcmd",
        locale="en",
    )
# HASHI-Fingerprint: hfp_7b0c8f4e587b45fba88a507399182eb5
