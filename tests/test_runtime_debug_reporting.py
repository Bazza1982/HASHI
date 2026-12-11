from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator.admin_local_testing import try_execute_slash_command_text
from orchestrator import (
    runtime_debug_reporting,
    runtime_media,
    runtime_session,
    terminal_console,
)
from orchestrator.config_json import new_config_json, read_config_json, write_config_json
from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime


class _Logger:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def _record(self, message: object, *args: object) -> None:
        rendered = str(message)
        if args:
            try:
                rendered = rendered % args
            except TypeError:
                pass
        self.messages.append(rendered)

    debug = _record
    info = _record
    warning = _record
    error = _record


def _runtime(tmp_path: Path) -> SimpleNamespace:
    session_dir = tmp_path / "logs" / "source" / "session"
    session_dir.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        name="source",
        global_config=SimpleNamespace(
            bridge_home=tmp_path,
            project_root=tmp_path,
            instance_id="HASHI1",
        ),
        config=SimpleNamespace(active_backend="codex-cli"),
        session_dir=session_dir,
        workspace_dir=tmp_path / "workspaces" / "source",
        logger=_Logger(),
        # A unit test must never reach the real HChat sender.  An unstubbed
        # runtime once delivered a synthetic report to a production instance.
        _debug_report_sender=lambda *_args: True,
    )


def _freeze_inbound_body(
    runtime: SimpleNamespace, request_id: str, body: str
) -> None:
    """Record what the inbound HChat entry reads from the received body."""

    metadata: dict[str, object] = {}
    runtime_debug_reporting.record_automatic_report_metadata(metadata, body)
    registry = getattr(runtime, "_request_meta_by_id", None)
    if not isinstance(registry, dict):
        registry = {}
        runtime._request_meta_by_id = registry
    registry[request_id] = {"request_metadata": metadata}


def test_instance_settings_round_trip_and_preserve_unknown_fields(tmp_path: Path):
    runtime = _runtime(tmp_path)
    path = runtime_debug_reporting.settings_path(runtime)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_config_json(
        path,
        new_config_json(path, {"version": 1, "extension": {"keep": True}}),
    )

    saved = runtime_debug_reporting.enable(
        runtime,
        target="zhaojun@HASHI1",
        journal=r"C:\Users\operator\Desktop\HASHI_Nightly_Batch_Inbox.md",
    )

    assert saved.enabled is True
    assert saved.target == "zhaojun@HASHI1"
    assert saved.journal == r"C:\Users\operator\Desktop\HASHI_Nightly_Batch_Inbox.md"
    assert read_config_json(path)["extension"] == {"keep": True}

    another_agent = _runtime(tmp_path)
    another_agent.name = "another"
    assert runtime_debug_reporting.load_settings(another_agent) == saved

    disabled = runtime_debug_reporting.disable(another_agent)
    assert disabled.enabled is False
    assert disabled.target == saved.target
    assert disabled.journal == saved.journal
    assert read_config_json(path)["extension"] == {"keep": True}


def test_enable_rejects_corrupt_state_without_overwriting_it(tmp_path: Path):
    runtime = _runtime(tmp_path)
    path = runtime_debug_reporting.settings_path(runtime)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"{broken")
    before = path.read_bytes()

    with pytest.raises(ValueError):
        runtime_debug_reporting.enable(
            runtime,
            target="zhaojun@HASHI1",
            journal="journal.md",
        )

    assert path.read_bytes() == before


@pytest.mark.parametrize("target", ["", "all", "@team", "bad target", "agent@@HASHI1"])
def test_enable_requires_one_agent_target(tmp_path: Path, target: str):
    with pytest.raises(ValueError):
        runtime_debug_reporting.enable(
            _runtime(tmp_path),
            target=target,
            journal="journal.md",
        )


def test_report_contains_error_provenance_and_receiver_instructions(tmp_path: Path):
    runtime = _runtime(tmp_path)
    settings = runtime_debug_reporting.DebugReportingSettings(
        enabled=True,
        target="zhaojun@HASHI1",
        journal=r"C:\Users\operator\Desktop\HASHI_Nightly_Batch_Inbox.md",
    )

    message = runtime_debug_reporting.build_report_message(
        runtime,
        "req-source-0001",
        {
            "success": False,
            "error": "Bad Request",
            "source": "text",
            "summary": "Browser verification",
            "error_code": "PROVIDER_BAD_REQUEST",
            "http_status": 400,
            "side_effects_possible": True,
        },
        settings,
    )

    assert "HASHI AUTOMATED DEBUG REPORT" in message
    assert "HASHI1" in message
    assert "source" in message
    assert "req-source-0001" in message
    assert "PROVIDER_BAD_REQUEST" in message
    assert "Bad Request" in message
    assert str(runtime.session_dir / "errors.log") in message
    assert settings.journal in message
    assert "do not create a duplicate" in message
    assert "Do not fix" in message


@pytest.mark.asyncio
async def test_automatic_debug_report_completion_is_not_replied_to_source(
    tmp_path: Path,
):
    from tools.hchat_send import format_hchat_message

    receiver = object.__new__(FlexibleAgentRuntime)
    receiver.name = "zhaojun"
    receiver.logger = _Logger()
    replies: list[str] = []

    async def enqueue_reply(text: str, **_kwargs):
        replies.append(text)
        return "unexpected-reply"

    receiver.orchestrator = SimpleNamespace(
        runtimes=[SimpleNamespace(name="source", enqueue_api_text=enqueue_reply)]
    )
    settings = runtime_debug_reporting.DebugReportingSettings(
        enabled=True,
        target="zhaojun@HASHI1",
        journal="journal.md",
    )
    report = runtime_debug_reporting.build_report_message(
        _runtime(tmp_path),
        "req-source-one-way",
        {"success": False, "error": "backend failed", "source": "text"},
        settings,
    )
    item = SimpleNamespace(
        request_id="req-diagnosis",
        prompt=format_hchat_message("source", "HASHI1", report),
        request_metadata={},
    )

    outcome = await FlexibleAgentRuntime._hchat_route_reply(
        receiver,
        item,
        "Diagnosis recorded in the configured journal.",
    )

    assert outcome is None
    assert replies == []
    assert any(
        "Automatic debug report reply suppressed" in line
        for line in receiver.logger.messages
    )


@pytest.mark.asyncio
async def test_forward_failure_uses_existing_hchat_sender_exactly_once(tmp_path: Path):
    runtime = _runtime(tmp_path)
    runtime_debug_reporting.enable(
        runtime,
        target="zhaojun@HASHI1",
        journal="journal.md",
    )
    calls: list[tuple[str, str, str]] = []
    runtime._debug_report_sender = (
        lambda target, from_agent, message: calls.append(
            (target, from_agent, message)
        )
        or True
    )

    forwarded = await runtime_debug_reporting.forward_failure_once(
        runtime,
        "req-source-0002",
        {"success": False, "error": "backend failed", "source": "text"},
    )

    assert forwarded is True
    assert len(calls) == 1
    assert calls[0][0:2] == ("zhaojun@HASHI1", "source")
    assert "backend failed" in calls[0][2]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"success": True, "error": ""},
        {"success": False, "error": "stopped", "interrupted": True},
        {"success": False, "error": "peer task failed", "source": "bridge:hchat"},
        {"success": False, "error": "peer reply failed", "source": "hchat-reply:agent"},
    ],
)
async def test_forward_skips_non_error_and_recursive_hchat_paths(
    tmp_path: Path, payload: dict
):
    runtime = _runtime(tmp_path)
    runtime_debug_reporting.enable(
        runtime,
        target="zhaojun@HASHI1",
        journal="journal.md",
    )
    calls: list[object] = []
    runtime._debug_report_sender = lambda *_args: calls.append(_args) or True

    assert not await runtime_debug_reporting.forward_failure_once(
        runtime, "req-source-0003", payload
    )
    assert calls == []


@pytest.mark.asyncio
async def test_failed_forward_is_logged_and_never_raised(tmp_path: Path):
    runtime = _runtime(tmp_path)
    runtime_debug_reporting.enable(
        runtime,
        target="zhaojun@HASHI1",
        journal="journal.md",
    )
    calls = 0

    def fail(*_args):
        nonlocal calls
        calls += 1
        raise RuntimeError("peer offline")

    runtime._debug_report_sender = fail

    assert not await runtime_debug_reporting.forward_failure_once(
        runtime,
        "req-source-0004",
        {"success": False, "error": "backend failed", "source": "text"},
    )
    assert calls == 1
    assert any("hchat_dispatch_internal_error" in line and "operr_" in line for line in runtime.logger.messages)
    assert all("peer offline" not in line for line in runtime.logger.messages)


@pytest.mark.asyncio
async def test_terminal_listener_schedules_failure_without_blocking_listeners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    runtime = object.__new__(FlexibleAgentRuntime)
    runtime.name = "source"
    runtime.logger = _Logger()
    runtime._request_listeners = {}
    runtime._pending_request_results = {}
    runtime.request_activity = SimpleNamespace(complete=lambda *_args, **_kwargs: None)

    monkeypatch.setattr(
        runtime_session,
        "finish_request_from_listener",
        lambda _runtime, _request_id, proposed: runtime_session.TerminalResolution(
            payload=dict(proposed),
            run={},
            continuity_status="captured",
        ),
    )

    async def finish_voice(*_args, **_kwargs):
        return None

    monkeypatch.setattr(runtime_media, "finish_native_voice_transcript_path", finish_voice)
    monkeypatch.setattr(terminal_console, "finish_request", lambda *_args, **_kwargs: None)
    scheduled: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        runtime_debug_reporting,
        "schedule_failure_report",
        lambda _runtime, request_id, payload: scheduled.append(
            (request_id, dict(payload))
        ),
    )

    payload = {"success": False, "error": "backend failed", "source": "text"}
    await FlexibleAgentRuntime._notify_request_listeners(runtime, "req-source-0005", payload)

    assert scheduled == [
        ("req-source-0005", {**payload, "continuity_status": "captured"})
    ]


@pytest.mark.asyncio
async def test_debug_command_configures_instance_reporting_and_keeps_manual_form(
    tmp_path: Path,
):
    runtime = object.__new__(FlexibleAgentRuntime)
    runtime.name = "source"
    runtime.workspace_dir = tmp_path / "workspaces" / "source"
    runtime.global_config = SimpleNamespace(
        bridge_home=tmp_path,
        project_root=tmp_path,
        instance_id="HASHI1",
    )
    runtime.config = SimpleNamespace(active_backend="codex-cli")
    runtime.skill_manager = None
    runtime._is_authorized_user = lambda user_id: user_id == 7
    replies: list[tuple[str, dict]] = []

    async def reply(_update, text, **kwargs):
        replies.append((text, kwargs))

    runtime._reply_text = reply
    update = SimpleNamespace(effective_user=SimpleNamespace(id=7))
    context = SimpleNamespace(
        args=[
            "on",
            "zhaojun@HASHI1",
            r"C:\Users\operator\Desktop\HASHI",
            "Nightly",
            "Batch.md",
        ]
    )

    await FlexibleAgentRuntime.cmd_debug(runtime, update, context)

    settings = runtime_debug_reporting.load_settings(runtime)
    assert settings.enabled is True
    assert settings.target == "zhaojun@HASHI1"
    assert settings.journal == r"C:\Users\operator\Desktop\HASHI Nightly Batch.md"
    assert "zhaojun@HASHI1" in replies[-1][0]
    assert "HASHI Nightly Batch.md" in replies[-1][0]
    assert replies[-1][1]["parse_mode"] == "HTML"

    context.args = ["off"]
    await FlexibleAgentRuntime.cmd_debug(runtime, update, context)
    assert runtime_debug_reporting.load_settings(runtime).enabled is False


@pytest.mark.asyncio
async def test_debug_on_requires_target_and_journal(tmp_path: Path):
    runtime = object.__new__(FlexibleAgentRuntime)
    runtime.name = "source"
    runtime.workspace_dir = tmp_path / "workspaces" / "source"
    runtime.global_config = SimpleNamespace(
        bridge_home=tmp_path,
        project_root=tmp_path,
        instance_id="HASHI1",
    )
    runtime.config = SimpleNamespace(active_backend="codex-cli")
    runtime.skill_manager = None
    runtime._is_authorized_user = lambda _user_id: True
    replies: list[str] = []

    async def reply(_update, text, **_kwargs):
        replies.append(text)

    runtime._reply_text = reply
    update = SimpleNamespace(effective_user=SimpleNamespace(id=7))

    await FlexibleAgentRuntime.cmd_debug(
        runtime,
        update,
        SimpleNamespace(args=["on", "zhaojun@HASHI1"]),
    )

    assert not runtime_debug_reporting.settings_path(runtime).exists()
    assert "/debug on" in replies[-1]


@pytest.mark.parametrize(
    ("journal", "journal_arg"),
    [
        (
            r"C:\Users\operator\Desktop\HASHI_Nightly_Batch_Inbox.md",
            r"C:\Users\operator\Desktop\HASHI_Nightly_Batch_Inbox.md",
        ),
        (
            r"C:\Users\operator\Desktop\HASHI Nightly Batch Inbox.md",
            r'"C:\Users\operator\Desktop\HASHI Nightly Batch Inbox.md"',
        ),
    ],
)
@pytest.mark.asyncio
async def test_local_command_preserves_windows_journal_path(
    tmp_path: Path,
    journal: str,
    journal_arg: str,
):
    runtime = object.__new__(FlexibleAgentRuntime)
    runtime.name = "source"
    runtime.workspace_dir = tmp_path / "workspaces" / "source"
    runtime.global_config = SimpleNamespace(
        authorized_id=7,
        bridge_home=tmp_path,
        project_root=tmp_path,
        instance_id="HASHI1",
        ui_language="en",
    )
    runtime.config = SimpleNamespace(active_backend="codex-cli")
    runtime.skill_manager = None
    runtime.logger = _Logger()
    runtime._is_authorized_user = lambda user_id: user_id == 7
    runtime._is_command_allowed = lambda _command: True
    replies: list[str] = []

    async def reply(_update, text, **_kwargs):
        replies.append(text)

    runtime._reply_text = reply
    result = await try_execute_slash_command_text(
        runtime,
        f"/debug on zhaojun@HASHI1 {journal_arg}",
    )

    assert result is not None
    assert result["ok"] is True
    assert result["args"][-1] == journal
    assert runtime_debug_reporting.load_settings(runtime).journal == journal


@pytest.mark.asyncio
async def test_a_failed_report_is_never_answered_by_another_report(tmp_path: Path):
    """The 2026-12-08 storm: one failure, at most one report, no amplification."""

    runtime = _runtime(tmp_path)
    runtime.name = "angie"
    runtime.global_config = SimpleNamespace(
        bridge_home=tmp_path,
        project_root=tmp_path,
        instance_id="HASHI4",
    )
    runtime_debug_reporting.enable(
        runtime,
        target="zhaojun@HASHI4",
        journal="journal.md",
    )
    calls: list[tuple[str, str, str]] = []
    runtime._debug_report_sender = (
        lambda target, from_agent, message: calls.append(
            (target, from_agent, message)
        )
        or True
    )

    assert await runtime_debug_reporting.forward_failure_once(
        runtime,
        "req-angie-0001",
        {"success": False, "error": "shadow_offline", "source": "text"},
    )

    # Every later failure is the report itself failing after delivery: an
    # inbound HChat turn whose received body carries the reserved marker.
    report_body = runtime_debug_reporting.build_report_message(
        runtime,
        "req-angie-0001",
        {"success": False, "error": "shadow_offline", "source": "text"},
        runtime_debug_reporting.load_settings(runtime),
    )
    assert runtime_debug_reporting.is_automatic_debug_report_message(
        report_body
    )
    for index in range(20):
        request_id = f"req-angie-{index:04d}"
        _freeze_inbound_body(runtime, request_id, report_body)
        assert not await runtime_debug_reporting.forward_failure_once(
            runtime,
            request_id,
            {"success": False, "error": "shadow_offline", "source": "hchat"},
        )

    assert len(calls) == 1
    assert calls[0][0] == "zhaojun@HASHI4"


@pytest.mark.asyncio
async def test_scheduling_never_queues_a_report_of_a_report(tmp_path: Path):
    runtime = _runtime(tmp_path)
    runtime.name = "angie"
    runtime.global_config = SimpleNamespace(
        bridge_home=tmp_path,
        project_root=tmp_path,
        instance_id="HASHI4",
    )
    runtime_debug_reporting.enable(
        runtime,
        target="zhaojun@HASHI4",
        journal="journal.md",
    )
    calls: list[tuple[str, str, str]] = []
    runtime._debug_report_sender = (
        lambda target, from_agent, message: calls.append(
            (target, from_agent, message)
        )
        or True
    )

    report_body = runtime_debug_reporting.build_report_message(
        runtime,
        "req-angie-0001",
        {"success": False, "error": "shadow_offline", "source": "text"},
        runtime_debug_reporting.load_settings(runtime),
    )
    _freeze_inbound_body(runtime, "req-angie-0002", report_body)

    scheduled = runtime_debug_reporting.schedule_failure_report(
        runtime,
        "req-angie-0002",
        {"success": False, "error": "shadow_offline", "source": "hchat"},
    )

    assert scheduled is None

    ordinary = runtime_debug_reporting.schedule_failure_report(
        runtime,
        "req-angie-0300",
        {"success": False, "error": "shadow_offline", "source": "hchat"},
    )
    assert ordinary is not None
    await ordinary
    # Exactly the ordinary task's failure was sent; nothing answered a report.
    assert [call[0] for call in calls] == ["zhaojun@HASHI4"]


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["source@HASHI1", "source"])
async def test_a_failure_is_never_reported_to_the_failing_agent_itself(
    tmp_path: Path, target: str
):
    runtime = _runtime(tmp_path)
    runtime_debug_reporting.enable(runtime, target=target, journal="journal.md")
    calls: list[tuple[str, str, str]] = []
    runtime._debug_report_sender = (
        lambda target, from_agent, message: calls.append(
            (target, from_agent, message)
        )
        or True
    )

    assert not await runtime_debug_reporting.forward_failure_once(
        runtime,
        "req-source-self",
        {"success": False, "error": "backend failed", "source": "text"},
    )
    assert calls == []


@pytest.mark.asyncio
async def test_the_same_agent_name_on_another_instance_is_still_reported_to(
    tmp_path: Path,
):
    runtime = _runtime(tmp_path)
    runtime_debug_reporting.enable(
        runtime,
        target="source@EXAMPLE-WINDOWS-HOST",
        journal="journal.md",
    )
    calls: list[tuple[str, str, str]] = []
    runtime._debug_report_sender = (
        lambda target, from_agent, message: calls.append(
            (target, from_agent, message)
        )
        or True
    )

    assert await runtime_debug_reporting.forward_failure_once(
        runtime,
        "req-source-other-instance",
        {"success": False, "error": "backend failed", "source": "text"},
    )
    assert [call[0] for call in calls] == ["source@EXAMPLE-WINDOWS-HOST"]


@pytest.mark.asyncio
async def test_an_ordinary_inbound_hchat_task_still_reports_its_failure(
    tmp_path: Path,
):
    """Only our own reports are suppressed; ordinary inbound HChat still reports."""

    runtime = _runtime(tmp_path)
    runtime.name = "angie"
    runtime.global_config = SimpleNamespace(
        bridge_home=tmp_path,
        project_root=tmp_path,
        instance_id="HASHI4",
    )
    runtime_debug_reporting.enable(
        runtime,
        target="zhaojun@HASHI4",
        journal="journal.md",
    )
    calls: list[tuple[str, str, str]] = []
    runtime._debug_report_sender = (
        lambda target, from_agent, message: calls.append(
            (target, from_agent, message)
        )
        or True
    )
    _freeze_inbound_body(
        runtime, "req-angie-0301", "angie, the render worker went offline again"
    )

    assert await runtime_debug_reporting.forward_failure_once(
        runtime,
        "req-angie-0301",
        {"success": False, "error": "shadow_offline", "source": "hchat"},
    )
    assert len(calls) == 1
    assert calls[0][0] == "zhaojun@HASHI4"


def test_the_ingress_records_the_marker_only_for_our_own_reports(tmp_path: Path):
    runtime = _runtime(tmp_path)
    body = runtime_debug_reporting.build_report_message(
        runtime,
        "req-source-0200",
        {"success": False, "error": "backend failed", "source": "text"},
        runtime_debug_reporting.DebugReportingSettings(
            enabled=True, target="zhaojun@HASHI1", journal="journal.md"
        ),
    )

    report_metadata: dict[str, object] = {}
    runtime_debug_reporting.record_automatic_report_metadata(report_metadata, body)
    assert report_metadata == {
        runtime_debug_reporting.AUTOMATIC_REPORT_METADATA_KEY: True
    }

    ordinary: dict[str, object] = {}
    runtime_debug_reporting.record_automatic_report_metadata(
        ordinary, "angie, the render worker went offline again"
    )
    assert ordinary == {}


def _enveloped_report(runtime: SimpleNamespace, request_id: str) -> str:
    """Build a report body the way the receiving ingress actually sees it."""

    from tools.hchat_send import format_hchat_message

    body = runtime_debug_reporting.build_report_message(
        runtime,
        request_id,
        {"success": False, "error": "shadow_offline", "source": "text"},
        runtime_debug_reporting.DebugReportingSettings(
            enabled=True, target="zhaojun@HASHI1", journal="journal.md"
        ),
    )
    return format_hchat_message("angie", "HASHI4", body)


def test_an_enveloped_report_body_is_still_recognised(tmp_path: Path):
    """The HChat display envelope prefixes the marker; it does not hide it."""

    runtime = _runtime(tmp_path)
    assert runtime_debug_reporting.is_automatic_debug_report_message(
        _enveloped_report(runtime, "req-source-0300")
    )
    assert not runtime_debug_reporting.is_automatic_debug_report_message(
        "[hchat from angie@HASHI4] angie, the render worker went offline again"
    )


QUOTED_MARKER_BODY = (
    "[hchat from angie@HASHI4] please check the task that carries this marker "
    "[HASHI AUTOMATED DEBUG REPORT]"
)


@pytest.mark.parametrize(
    "body",
    [
        # A normal sentence that merely quotes the marker at its end.
        QUOTED_MARKER_BODY,
        "请检查带这个日志标记的任务 [HASHI AUTOMATED DEBUG REPORT]",
        # The marker inside a sentence, not standing on a line of its own.
        "[hchat from angie@HASHI4] the run logged [HASHI AUTOMATED DEBUG REPORT]\n"
        "and then went quiet",
    ],
)
def test_a_body_that_only_quotes_the_marker_is_not_a_report(body: str) -> None:
    """Quoting the marker inside a sentence must not look like our report."""

    assert not runtime_debug_reporting.is_automatic_debug_report_message(body)


def test_our_own_report_is_still_recognised_in_every_shape(tmp_path: Path) -> None:
    """Control: the raw body, the enveloped body and the envelope-line form match."""

    from tools.hchat_send import format_hchat_message

    runtime = _runtime(tmp_path)
    raw = runtime_debug_reporting.build_report_message(
        runtime,
        "req-source-0320",
        {"success": False, "error": "shadow_offline", "source": "text"},
        runtime_debug_reporting.DebugReportingSettings(
            enabled=True, target="zhaojun@HASHI1", journal="journal.md"
        ),
    )
    assert runtime_debug_reporting.is_automatic_debug_report_message(raw)
    assert runtime_debug_reporting.is_automatic_debug_report_message(
        format_hchat_message("angie", "HASHI4", raw)
    )
    assert runtime_debug_reporting.is_automatic_debug_report_message(
        format_hchat_message(
            "angie", "HASHI4", raw, include_autoreply_instruction=False
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["hchat", "protocol:message", "hchat-exchange"])
async def test_a_task_quoting_the_marker_still_reports_its_failure(
    tmp_path: Path, source: str
) -> None:
    """A normal task that quoted the marker keeps its failure report."""

    runtime = _runtime(tmp_path)
    runtime_debug_reporting.enable(
        runtime, target="zhaojun@HASHI1", journal="journal.md"
    )
    calls: list[tuple[str, str, str]] = []
    runtime._debug_report_sender = (
        lambda target, from_agent, message: calls.append(
            (target, from_agent, message)
        )
        or True
    )
    _freeze_inbound_body(runtime, "req-quoted", QUOTED_MARKER_BODY)

    assert await runtime_debug_reporting.forward_failure_once(
        runtime,
        "req-quoted",
        {"success": False, "error": "shadow_offline", "source": source},
    )
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_task_quoting_the_marker_is_still_replied_to() -> None:
    """The same predicate gates replies; a quoting task reaches the reply path."""

    receiver = object.__new__(FlexibleAgentRuntime)
    receiver.name = "zhaojun"
    receiver.logger = _Logger()
    item = SimpleNamespace(
        request_id="req-quoted-reply",
        prompt=QUOTED_MARKER_BODY,
        # A one-way request answers this deterministically, right after the
        # marker guard, so the test never touches a transport.
        request_metadata={"_hchat_context": {"reply_policy": "no_reply"}},
    )

    outcome = await FlexibleAgentRuntime._hchat_route_reply(
        receiver, item, "here is the check you asked for"
    )

    assert outcome is None
    assert not any(
        "Automatic debug report reply suppressed" in line
        for line in receiver.logger.messages
    )
    assert any(
        "one-way (DO NOT REPLY) request" in line for line in receiver.logger.messages
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["hchat", "protocol:message", "hchat-exchange"])
async def test_every_ingress_skips_reporting_a_report(tmp_path: Path, source: str):
    """Remote and Exchange must not answer a report with another report."""

    runtime = _runtime(tmp_path)
    runtime_debug_reporting.enable(
        runtime, target="zhaojun@HASHI1", journal="journal.md"
    )
    calls: list[tuple[str, str, str]] = []
    runtime._debug_report_sender = (
        lambda target, from_agent, message: calls.append(
            (target, from_agent, message)
        )
        or True
    )
    _freeze_inbound_body(runtime, "req-marked", _enveloped_report(runtime, "req-1"))

    assert not await runtime_debug_reporting.forward_failure_once(
        runtime,
        "req-marked",
        {"success": False, "error": "shadow_offline", "source": source},
    )
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["protocol:message", "hchat-exchange"])
async def test_remote_and_exchange_tasks_still_report_their_failure(
    tmp_path: Path, source: str
):
    """Ordinary work arriving over those ingresses keeps reporting."""

    runtime = _runtime(tmp_path)
    runtime_debug_reporting.enable(
        runtime, target="zhaojun@HASHI1", journal="journal.md"
    )
    calls: list[tuple[str, str, str]] = []
    runtime._debug_report_sender = (
        lambda target, from_agent, message: calls.append(
            (target, from_agent, message)
        )
        or True
    )
    _freeze_inbound_body(
        runtime, "req-ordinary", "[hchat from angie@HASHI4] please render this"
    )

    assert await runtime_debug_reporting.forward_failure_once(
        runtime,
        "req-ordinary",
        {"success": False, "error": "shadow_offline", "source": source},
    )
    assert len(calls) == 1


def test_a_report_kept_on_the_envelope_line_is_still_recognised(tmp_path: Path):
    """A renderer that keeps the marker on the envelope line still matches."""

    from tools.hchat_send import format_hchat_message

    runtime = _runtime(tmp_path)
    body = runtime_debug_reporting.build_report_message(
        runtime,
        "req-source-0301",
        {"success": False, "error": "shadow_offline", "source": "text"},
        runtime_debug_reporting.DebugReportingSettings(
            enabled=True, target="zhaojun@HASHI1", journal="journal.md"
        ),
    )
    enveloped = format_hchat_message(
        "angie", "HASHI4", body, include_autoreply_instruction=False
    )
    assert enveloped.splitlines()[0].endswith(
        runtime_debug_reporting._REPORT_MARKER
    )
    assert runtime_debug_reporting.is_automatic_debug_report_message(enveloped)
