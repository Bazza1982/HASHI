from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from orchestrator import runtime_lifecycle


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "warning", "incident"])
async def test_loaded_identity_placeholder_limit_preserves_execution_and_terminal(
    tmp_path, monkeypatch, failure
):
    import json
    from datetime import timedelta
    from types import MethodType
    from unittest.mock import AsyncMock

    from telegram.error import RetryAfter
    from adapters.base import BackendResponse
    from orchestrator import telegram_delivery_failover as failover, ui_language
    from orchestrator.config import ConfigManager
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
    from orchestrator.request_activity import RequestActivityStore
    from orchestrator.session_store import SessionStore
    from orchestrator.telegram_delivery_state import DeliveryStateError
    from tests.test_config import _minimal_flex_agent, _write_base_files
    from tests.test_runtime_pipeline import _Bot, _item, _runtime, _set_stream_policy

    row = _minimal_flex_agent()
    row.update(name="source", workspace_dir="workspaces/source",
               system_md="workspaces/source/agent.md",
               allowed_backends=["codex-cli"], active_backend="codex-cli",
               agent_lifecycle_id="a" * 32,
               extra={"telegram_stream_enabled": True})
    config_path, secrets_path = _write_base_files(tmp_path, row)
    document = json.loads(config_path.read_text(encoding="utf-8"))
    document["global"].update(instance_id="HASHI1", authorized_id=123)
    config_path.write_text(json.dumps(document), encoding="utf-8")
    secrets_path.write_text(json.dumps({"authorized_telegram_id": 123}), encoding="utf-8")
    global_config, agents, _ = ConfigManager(
        config_path, secrets_path, bridge_home=tmp_path, code_root=tmp_path
    ).load()
    runtime = _runtime()
    runtime.name = "source"
    runtime.backend_manager.response = BackendResponse(is_success=True, text="completed once", duration_ms=0)
    runtime.config = agents[0]
    runtime.global_config = global_config
    runtime.workspace_dir = agents[0].workspace_dir
    runtime.token = "synthetic-source-token"
    runtime.startup_success = True
    runtime.app.bot = _Bot(send_error=RetryAfter(timedelta(seconds=5)))
    _set_stream_policy(runtime, placeholder=True, typing=True)

    alternate = SimpleNamespace(
        name="lin_yueru", workspace_dir=tmp_path/"workspaces"/"lin_yueru",
        config=SimpleNamespace(extra={"agent_lifecycle_id": "b" * 32},
                               telegram_token_key="lin_yueru"),
        global_config=global_config, token="synthetic-alternate-token",
        telegram_connected=True, startup_success=True, app=SimpleNamespace(bot=_Bot()),
    )
    alternate.workspace_dir.mkdir(parents=True)
    async def send_warning(chat_id, text, **kwargs):
        return await alternate.app.bot.send_message(chat_id=chat_id, text=text)
    alternate._send_text = send_warning
    kernel = SimpleNamespace(runtimes=[runtime, alternate], raw_config={})
    runtime.orchestrator = alternate.orchestrator = kernel
    if failure == "warning":
        async def fail_warning(*args, **kwargs):
            raise OSError("isolated notification state unavailable")
        monkeypatch.setattr(failover, "_prepare_warning", fail_warning)
    elif failure == "incident":
        def fail_incident(*args, **kwargs):
            raise DeliveryStateError("isolated private owner detail")
        monkeypatch.setattr(failover, "_agent_record", fail_incident)

    runtime.session_store = SessionStore(tmp_path/"sessions.sqlite3", instance_id="HASHI1")
    session = runtime.session_store.create_session(owner_id="123", agent_id=runtime.name,
                                                   title="limit recovery")
    accepted = runtime.session_store.accept_run(
        session_id=session["session_id"], owner_id="123", agent_id=runtime.name,
        request_id=f"req-rate-limit-{failure or 'healthy'}", text="One task", source="text",
        idempotency_key="rate-limit-once",
    )
    item = _item(request_id=accepted.request_id, session_id=session["session_id"],
                 run_id=accepted.run_id, context_generation=1, owner_id="123",
                 source="text", session_surface="telegram", session_channel_key="default")
    runtime.queue = asyncio.Queue()
    runtime.request_activity = RequestActivityStore()
    runtime.request_activity.start(item.request_id)
    runtime._request_listeners = {}
    runtime._pending_request_results = {}
    runtime._notify_request_listeners = MethodType(FlexibleAgentRuntime._notify_request_listeners, runtime)
    runtime._remote_backend_block_reason = lambda source: None
    runtime._notify_right_brain_started = lambda *a, **k: None
    runtime._notify_right_brain_completed = lambda *a, **k: None
    runtime._notify_right_brain_interrupted = lambda *a, **k: None
    runtime.error_logger.exception = lambda *a, **k: None
    monkeypatch.setattr(runtime_lifecycle.runtime_workzone, "activate_backend_state", AsyncMock())
    monkeypatch.setattr("orchestrator.runtime_media.finish_native_voice_transcript_path", AsyncMock())
    monkeypatch.setattr("orchestrator.frontend_whatsapp_mirror.deliver_whatsapp_mirror", AsyncMock())
    monkeypatch.setattr("orchestrator.runtime_debug_reporting.schedule_terminal_diagnostic", lambda *a, **k: None)
    monkeypatch.setattr("orchestrator.runtime_debug_reporting.schedule_failure_report", lambda *a, **k: None)
    monkeypatch.setattr(ui_language, "preferred_locale", lambda *a, **k: "en")
    delivered = []
    async def deliver_final(**kwargs):
        delivered.append(kwargs["text"])
        assert await failover.handle_blocked_send(
            runtime, chat_id=item.chat_id, request_id=item.request_id,
            purpose="response", text=kwargs["text"]
        )
        return 0.0, 0
    runtime.send_long_message = deliver_final

    await runtime.queue.put(item)
    await runtime_lifecycle._process_single_item(runtime, await runtime.queue.get())
    await runtime.queue.join()
    result = runtime._pending_request_results[item.request_id]
    reopened = SessionStore(tmp_path/"sessions.sqlite3", instance_id="HASHI1")
    terminal = reopened.get_run(accepted.run_id)
    if failure == "incident":
        assert result.get("error_code") == "TELEGRAM_RATE_LIMIT_RECOVERY_FAILED", result
        assert result["error_retryable"] is False
        assert runtime.backend_manager.calls == []
        assert terminal["state"] == "failed"
        public = result["public_failure"]["text"]
        assert "5" in public and result["error_code"] in public
        assert "Backend error" not in public
        assert "isolated private owner detail" not in public
        assert not delivered
    else:
        assert terminal["state"] == "completed", result.get("error")
        assert result["success"] is True
        assert len(runtime.backend_manager.calls) == 1
        assert len(delivered) == 1
        record = failover.load_health_state(runtime)["agents"][runtime.name]
        assert record["owner"]["agent_lifecycle_id"] == "a" * 32
        assert record["status"] == "blocked" and record["retry_after_s"] == 5
        assert list((runtime.workspace_dir/"undelivered").glob("*.json"))
        assert len(alternate.app.bot.sent) == (0 if failure else 1)
        assert not getattr(runtime, "retry_scheduled", False)


@pytest.mark.asyncio
async def test_prompt_failure_finishes_durable_run_and_visible_activity(tmp_path,monkeypatch):
    from types import MethodType
    from unittest.mock import AsyncMock
    from tests.test_runtime_pipeline import _runtime, _item
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
    from orchestrator.phone_context_handoff import PhoneContextError
    from orchestrator.request_activity import RequestActivityStore
    from orchestrator.session_store import SessionStore
    runtime=_runtime()
    runtime.session_store=SessionStore(tmp_path/"sessions.sqlite3",instance_id="HASHI1")
    session=runtime.session_store.create_session(owner_id="owner",agent_id=runtime.name,title="test")
    accepted=runtime.session_store.accept_run(session_id=session["session_id"],owner_id="owner",
        agent_id=runtime.name,request_id="req-context-error",text="Read the test status",
        source="session-api",idempotency_key="context-error")
    item=_item(request_id=accepted.request_id,session_id=session["session_id"],run_id=accepted.run_id,
        context_generation=1,owner_id="owner",source="session-api",session_surface="workbench",
        session_channel_key="default")
    runtime.request_activity=RequestActivityStore()
    runtime.request_activity.start(item.request_id)
    runtime.queue=asyncio.Queue()
    runtime._request_listeners={}
    runtime._pending_request_results={}
    runtime._notify_request_listeners=MethodType(FlexibleAgentRuntime._notify_request_listeners,runtime)
    runtime._remote_backend_block_reason=lambda source: None
    runtime._notify_right_brain_interrupted=lambda *args,**kwargs: None
    runtime.error_logger.exception=lambda message: None
    monkeypatch.setattr(runtime_lifecycle.runtime_workzone,"activate_backend_state",AsyncMock())
    async def fail_prompt(*args,**kwargs):
        raise PhoneContextError("phone_context_handoff_unavailable",source=session["session_id"])
    monkeypatch.setattr(runtime_lifecycle.runtime_pipeline,"build_turn_prompt",fail_prompt)
    monkeypatch.setattr("orchestrator.runtime_media.finish_native_voice_transcript_path",AsyncMock())
    monkeypatch.setattr("orchestrator.frontend_whatsapp_mirror.deliver_whatsapp_mirror",AsyncMock())
    monkeypatch.setattr("orchestrator.runtime_debug_reporting.schedule_terminal_diagnostic",lambda *a,**k: None)
    monkeypatch.setattr("orchestrator.runtime_debug_reporting.schedule_failure_report",lambda *a,**k: None)
    await runtime.queue.put(item)
    task=asyncio.create_task(runtime_lifecycle.process_queue(runtime))
    try:
        await asyncio.wait_for(runtime.queue.join(),timeout=2)
    finally:
        task.cancel()
        await task
    run=runtime.session_store.get_run(accepted.run_id)
    assert run["state"]=="failed"
    activity=runtime.request_activity.poll(item.request_id)
    assert activity["terminal"] is True and activity["state"]=="failed"
    assert runtime.backend_manager.calls==[]
    restored=SessionStore(tmp_path/"sessions.sqlite3",instance_id="HASHI1")
    assert restored.get_run(accepted.run_id)["state"]=="failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "terminal_fault", [None, "before_commit", "after_commit", "readback", "missing_run"]
)
async def test_user_stop_cancellation_persists_stopped_run_for_refresh(
    tmp_path, monkeypatch, terminal_fault
):
    from types import MethodType
    from unittest.mock import AsyncMock

    from orchestrator import runtime_control, ui_language
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
    from orchestrator.request_activity import RequestActivityStore
    from orchestrator.session_store import SessionNotFound, SessionStore
    from tests.test_runtime_pipeline import _item, _runtime

    runtime = _runtime()
    database = tmp_path / "sessions.sqlite3"
    runtime.session_store = SessionStore(database, instance_id="HASHI1")
    owner = "owner"
    session = runtime.session_store.create_session(
        owner_id=owner, agent_id=runtime.name, title="stop refresh"
    )
    accepted = runtime.session_store.accept_run(
        session_id=session["session_id"],
        owner_id=owner,
        agent_id=runtime.name,
        request_id="req-user-stop",
        text="Keep working until stopped",
        source="session-api",
        idempotency_key="user-stop-refresh",
    )
    item = _item(
        request_id=accepted.request_id,
        session_id=session["session_id"],
        run_id=accepted.run_id,
        context_generation=1,
        owner_id=owner,
        source="session-api",
        session_surface="workbench",
        session_channel_key="default",
    )
    runtime.request_activity = RequestActivityStore()
    runtime.request_activity.start(item.request_id)
    runtime.queue = asyncio.Queue()
    runtime._request_listeners = {}
    runtime._pending_request_results = {}
    runtime._background_request_ids = set()
    runtime._request_meta_by_id = {}
    runtime._session_executions = {}
    runtime._session_execution_tasks = {}
    runtime._notify_request_listeners = MethodType(
        FlexibleAgentRuntime._notify_request_listeners, runtime
    )
    runtime._remote_backend_block_reason = lambda _source: None
    runtime._notify_right_brain_interrupted = lambda *args, **kwargs: None
    runtime._is_authorized_user = lambda _user_id: True
    runtime._reply_text = AsyncMock()
    runtime.error_logger.exception = lambda _message: None

    entered_prompt_build = asyncio.Event()

    async def hold_prompt_build(*_args, **_kwargs):
        entered_prompt_build.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(
        runtime_lifecycle.runtime_workzone, "activate_backend_state", AsyncMock()
    )
    monkeypatch.setattr(
        runtime_lifecycle.runtime_pipeline, "build_turn_prompt", hold_prompt_build
    )
    monkeypatch.setattr(
        "orchestrator.runtime_media.finish_native_voice_transcript_path", AsyncMock()
    )
    monkeypatch.setattr(
        "orchestrator.frontend_whatsapp_mirror.deliver_whatsapp_mirror", AsyncMock()
    )
    monkeypatch.setattr(
        "orchestrator.runtime_debug_reporting.schedule_terminal_diagnostic",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "orchestrator.runtime_debug_reporting.schedule_failure_report",
        lambda *args, **kwargs: None,
    )

    await runtime.queue.put(item)
    dequeued = await runtime.queue.get()
    execution_task = asyncio.create_task(
        runtime_lifecycle._process_single_item(runtime, dequeued)
    )
    runtime._session_execution_tasks[item.request_id] = execution_task
    await asyncio.wait_for(entered_prompt_build.wait(), timeout=2)
    assert runtime.session_store.get_run(accepted.run_id)["state"] == "running"

    message = SimpleNamespace(text="/stop", chat=SimpleNamespace(id=123))
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=123),
        effective_chat=SimpleNamespace(id=123),
        effective_message=message,
        message=message,
    )
    write_attempts = []
    if terminal_fault in {"before_commit", "after_commit"}:
        original_finish = runtime.session_store.finish_request

        def finish_with_fault(*args, **kwargs):
            write_attempts.append(1)
            if terminal_fault == "before_commit":
                raise OSError("isolated terminal write failed before commit")
            original_finish(*args, **kwargs)
            raise OSError("isolated terminal write reported an error after commit")

        monkeypatch.setattr(runtime.session_store, "finish_request", finish_with_fault)
    elif terminal_fault in {"readback", "missing_run"}:

        def readback_with_fault(*args, **kwargs):
            if terminal_fault == "missing_run":
                raise SessionNotFound("isolated Run could not be found")
            raise OSError("isolated terminal readback failed")

        monkeypatch.setattr(runtime.session_store, "get_run_by_request", readback_with_fault)
    await runtime_control.cmd_stop(runtime, update, SimpleNamespace(args=[]))

    assert execution_task.done()
    reopened = SessionStore(database, instance_id="HASHI1")
    expected_state = "running" if terminal_fault == "before_commit" else "stopped"
    assert reopened.get_run(accepted.run_id, owner_id=owner)["state"] == expected_state
    events = reopened.events(session["session_id"], owner_id=owner)
    assert [event["kind"] for event in events].count("run.stopped") == (
        0 if terminal_fault == "before_commit" else 1
    )
    reply = runtime._reply_text.await_args.args[1]
    unconfirmed = ui_language.tr("control.stop.unconfirmed", count=1)
    if terminal_fault in {"before_commit", "readback", "missing_run"}:
        assert reply == unconfirmed
    else:
        assert reply != unconfirmed
        assert ui_language.tr("control.stop.stopped", count=0) in reply
    if terminal_fault in {"before_commit", "after_commit"}:
        assert len(write_attempts) == 1


class _Logger:
    def __init__(self):
        self.messages = []

    def info(self, message):
        self.messages.append(message)

    def warning(self, message):
        self.messages.append(message)


@pytest.mark.asyncio
async def test_terminal_run_releases_capability_task_by_request_id():
    released = []

    async def release(request_id):
        released.append(request_id)
        return 1

    runtime = SimpleNamespace(
        orchestrator=SimpleNamespace(cancel_capability_task=release),
        error_logger=_Logger(),
    )

    await runtime_lifecycle.release_capability_task(runtime, "req-terminal")

    assert released == ["req-terminal"]


@pytest.mark.asyncio
async def test_shutdown_cancels_long_batch_timeout_and_finalize_tasks():
    async def _wait_forever():
        await asyncio.Event().wait()

    async def _shutdown_backend():
        return None

    timeout_task = asyncio.create_task(_wait_forever())
    finalize_task = asyncio.create_task(_wait_forever())
    await asyncio.sleep(0)
    shutdown_states = []
    runtime = SimpleNamespace(
        name="zelda",
        logger=_Logger(),
        error_logger=_Logger(),
        is_shutting_down=False,
        _scheduled_retry_tasks=set(),
        _persona_background_status_tasks=set(),
        _background_tasks=set(),
        _long_buffer_timeout_task=timeout_task,
        _long_finalize_task=finalize_task,
        process_task=None,
        backend_manager=SimpleNamespace(shutdown=_shutdown_backend),
        startup_success=False,
        _mark_runtime_shutdown=lambda clean: shutdown_states.append(clean),
    )

    await runtime_lifecycle.shutdown(runtime)

    assert timeout_task.cancelled()
    assert finalize_task.cancelled()
    assert runtime._long_buffer_timeout_task is None
    assert runtime._long_finalize_task is None
    assert shutdown_states == [True]


@pytest.mark.asyncio
async def test_shutdown_marks_unclean_and_finishes_when_queue_ignores_cancel(monkeypatch):
    release_queue = asyncio.Event()
    queue_cancelled = asyncio.Event()
    backend_shutdown = asyncio.Event()
    shutdown_states = []

    async def _stubborn_queue():
        while not release_queue.is_set():
            try:
                await release_queue.wait()
            except asyncio.CancelledError:
                queue_cancelled.set()

    async def _shutdown_backend():
        backend_shutdown.set()

    process_task = asyncio.create_task(_stubborn_queue())
    await asyncio.sleep(0)
    runtime = SimpleNamespace(
        name="samantha",
        logger=_Logger(),
        error_logger=_Logger(),
        is_shutting_down=False,
        _scheduled_retry_tasks=set(),
        _persona_background_status_tasks=set(),
        _background_tasks=set(),
        process_task=process_task,
        backend_manager=SimpleNamespace(shutdown=_shutdown_backend),
        startup_success=False,
        _mark_runtime_shutdown=lambda clean: shutdown_states.append(clean),
    )
    monkeypatch.setattr(
        runtime_lifecycle,
        "RUNTIME_TASK_SHUTDOWN_TIMEOUT_SECONDS",
        0.01,
    )

    with pytest.raises(RuntimeError, match="shutdown was incomplete"):
        await asyncio.wait_for(runtime_lifecycle.shutdown(runtime), timeout=0.5)

    assert queue_cancelled.is_set()
    assert backend_shutdown.is_set()
    assert shutdown_states == [False]
    assert runtime.process_task is process_task
    release_queue.set()
    await process_task


@pytest.mark.asyncio
async def test_shutdown_skips_dormant_worker_updater_and_application_stop():
    shutdown_states = []

    async def _shutdown_backend():
        return None

    async def _not_running():
        raise RuntimeError("This Application is not running!")

    runtime = SimpleNamespace(
        name="samantha",
        logger=_Logger(),
        error_logger=_Logger(),
        is_shutting_down=False,
        _scheduled_retry_tasks=set(),
        _persona_background_status_tasks=set(),
        _background_tasks=set(),
        process_task=None,
        backend_manager=SimpleNamespace(shutdown=_shutdown_backend),
        startup_success=True,
        app=SimpleNamespace(
            updater=SimpleNamespace(running=False, stop=_not_running),
            running=False,
            stop=_not_running,
            shutdown=_not_running,
        ),
        _mark_runtime_shutdown=lambda clean: shutdown_states.append(clean),
    )

    await runtime_lifecycle.shutdown(runtime)

    assert shutdown_states == [True]
    assert len(runtime.error_logger.messages) == 1
    assert "telegram-app-shutdown" in runtime.error_logger.messages[0]


@pytest.mark.asyncio
async def test_shutdown_gives_telegram_updater_request_timeout_headroom(monkeypatch):
    shutdown_states = []
    calls = []

    async def _shutdown_backend():
        calls.append("backend")

    async def _slow_updater_stop():
        await asyncio.sleep(0.03)
        calls.append("telegram-updater")

    async def _stop_app():
        calls.append("telegram-app-stop")

    async def _shutdown_app():
        calls.append("telegram-app-shutdown")

    runtime = SimpleNamespace(
        name="sunny",
        logger=_Logger(),
        error_logger=_Logger(),
        is_shutting_down=False,
        _scheduled_retry_tasks=set(),
        _persona_background_status_tasks=set(),
        _background_tasks=set(),
        process_task=None,
        backend_manager=SimpleNamespace(shutdown=_shutdown_backend),
        startup_success=True,
        app=SimpleNamespace(
            updater=SimpleNamespace(running=True, stop=_slow_updater_stop),
            running=True,
            stop=_stop_app,
            shutdown=_shutdown_app,
        ),
        _mark_runtime_shutdown=lambda clean: shutdown_states.append(clean),
    )
    monkeypatch.setattr(
        runtime_lifecycle,
        "RUNTIME_SERVICE_SHUTDOWN_TIMEOUT_SECONDS",
        0.01,
    )
    monkeypatch.setattr(
        runtime_lifecycle,
        "RUNTIME_TELEGRAM_UPDATER_SHUTDOWN_TIMEOUT_SECONDS",
        0.1,
    )

    await runtime_lifecycle.shutdown(runtime)

    assert calls == [
        "backend",
        "telegram-updater",
        "telegram-app-stop",
        "telegram-app-shutdown",
    ]
    assert shutdown_states == [True]
    assert runtime.error_logger.messages == []


@pytest.mark.asyncio
async def test_control_only_success_finishes_durable_run_and_activity(
    tmp_path, monkeypatch
):
    from types import MethodType
    from unittest.mock import AsyncMock

    from adapters.base import BackendResponse
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
    from orchestrator.request_activity import RequestActivityStore
    from orchestrator.session_store import SessionStore
    from tests.test_runtime_pipeline import _item, _runtime

    runtime = _runtime()
    database = tmp_path / "sessions.sqlite3"
    runtime.session_store = SessionStore(database, instance_id="HASHI1")
    session = runtime.session_store.create_session(
        owner_id="owner", agent_id=runtime.name, title="control-only"
    )
    accepted = runtime.session_store.accept_run(
        session_id=session["session_id"],
        owner_id="owner",
        agent_id=runtime.name,
        request_id="req-control-only",
        text="Finish the task",
        source="session-api",
        idempotency_key="control-only",
    )
    fencing_token = runtime.session_store.mark_request_running(
        accepted.request_id,
        worker_id="test-worker",
    )
    item = _item(
        request_id=accepted.request_id,
        session_id=session["session_id"],
        run_id=accepted.run_id,
        owner_id="owner",
        source="session-api",
        session_surface="workbench",
        session_channel_key="default",
        silent=True,
        fencing_token=fencing_token,
    )
    runtime.request_activity = RequestActivityStore()
    runtime.request_activity.start(item.request_id)
    runtime._request_listeners = {}
    runtime._pending_request_results = {}
    runtime._notify_request_listeners = MethodType(
        FlexibleAgentRuntime._notify_request_listeners, runtime
    )
    monkeypatch.setattr(
        "orchestrator.runtime_media.finish_native_voice_transcript_path", AsyncMock()
    )
    monkeypatch.setattr(
        "orchestrator.runtime_debug_reporting.schedule_terminal_diagnostic",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "orchestrator.runtime_debug_reporting.schedule_failure_report",
        lambda *args, **kwargs: None,
    )
    response = BackendResponse(
        text='<memory_plus_update>{"write":false}</memory_plus_update>',
        duration_ms=1,
    )

    assert runtime_lifecycle.runtime_pipeline.response_has_deliverable_content(
        response
    ) is False
    await runtime_lifecycle.runtime_pipeline.handle_empty_success_response(
        runtime, item
    )

    run = runtime.session_store.get_run(accepted.run_id)
    activity = runtime.request_activity.poll(item.request_id)
    assert run["state"] == "failed"
    assert activity["terminal"] is True
    assert activity["state"] == "failed"
    restored = SessionStore(database, instance_id="HASHI1")
    assert restored.get_run(accepted.run_id)["state"] == "failed"



def _busy_claim_runtime(tmp_path, name="busy-claim"):
    """Real store and the real consumer entry for one queued request."""

    import asyncio
    from types import MethodType

    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
    from orchestrator.request_activity import RequestActivityStore
    from orchestrator.session_store import SessionStore
    from tests.test_runtime_pipeline import _item, _runtime

    runtime = _runtime()
    database = tmp_path / "sessions.sqlite3"
    runtime.session_store = SessionStore(database, instance_id="HASHI1")
    session = runtime.session_store.create_session(
        owner_id="owner", agent_id=runtime.name, title=name
    )
    accepted = runtime.session_store.accept_run(
        session_id=session["session_id"],
        owner_id="owner",
        agent_id=runtime.name,
        request_id="req-busy-claim",
        text="Serve this once the writer frees up",
        source="session-api",
        idempotency_key=name,
    )
    item = _item(
        request_id=accepted.request_id,
        session_id=session["session_id"],
        run_id=accepted.run_id,
        context_generation=1,
        owner_id="owner",
        source="session-api",
        session_surface="workbench",
        session_channel_key="default",
    )
    runtime.request_activity = RequestActivityStore()
    runtime.request_activity.start(item.request_id)
    runtime.queue = asyncio.Queue()
    runtime._request_listeners = {}
    runtime._pending_request_results = {}
    runtime._background_request_ids = set()
    runtime._request_meta_by_id = {}
    runtime._session_executions = {}
    runtime._session_execution_tasks = {}
    runtime._notify_request_listeners = MethodType(
        FlexibleAgentRuntime._notify_request_listeners, runtime
    )
    runtime._remote_backend_block_reason = lambda _source: None
    runtime._notify_right_brain_interrupted = lambda *args, **kwargs: None
    runtime._is_authorized_user = lambda _user_id: True
    runtime.error_logger.exception = lambda *args, **kwargs: None
    return runtime, database, session, accepted, item


def _second_same_session_request(runtime, session):
    from tests.test_runtime_pipeline import _item

    accepted = runtime.session_store.accept_run(
        session_id=session["session_id"],
        owner_id="owner",
        agent_id=runtime.name,
        request_id="req-busy-claim-second",
        text="Second request of the same Session",
        source="session-api",
        idempotency_key="busy-claim-second",
    )
    item = _item(
        request_id=accepted.request_id,
        session_id=session["session_id"],
        run_id=accepted.run_id,
        context_generation=1,
        owner_id="owner",
        source="session-api",
        session_surface="workbench",
        session_channel_key="default",
    )
    return accepted, item


def _hold_writer(database):
    """Hold the real SQLite writer from another connection until released."""

    import sqlite3
    import threading

    ready = threading.Event()
    release = threading.Event()

    def hold():
        with sqlite3.connect(database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            ready.set()
            release.wait(30)
            connection.rollback()

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    assert ready.wait(10)
    return release, thread


async def _wait_until(predicate, timeout=10.0):
    import time as _time

    deadline = _time.monotonic() + timeout
    while not predicate():
        if _time.monotonic() > deadline:
            raise AssertionError("condition was not reached in time")
        await asyncio.sleep(0.02)


def _count_busy_claims(monkeypatch, runtime, *, busy=None, fail=None):
    """Count writer reservations, optionally refusing every one of them."""

    from orchestrator.session_store import WriteReservationBusy

    original = runtime.session_store.mark_request_running
    attempts = []

    def claim(*args, **kwargs):
        attempts.append(1)
        if busy is not None:
            busy.set()
        if fail:
            raise WriteReservationBusy("database is locked")
        return original(*args, **kwargs)

    monkeypatch.setattr(runtime.session_store, "mark_request_running", claim)
    return attempts


def _patch_busy_claim_turn(monkeypatch, *, entered):
    """Stop the turn right after the claim so the test observes the Run."""

    import asyncio
    from unittest.mock import AsyncMock

    async def hold_prompt(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(
        runtime_lifecycle.runtime_workzone, "activate_backend_state", AsyncMock()
    )
    monkeypatch.setattr(
        runtime_lifecycle.runtime_pipeline, "build_turn_prompt", hold_prompt
    )
    monkeypatch.setattr(
        "orchestrator.runtime_media.finish_native_voice_transcript_path", AsyncMock()
    )
    monkeypatch.setattr(
        "orchestrator.frontend_whatsapp_mirror.deliver_whatsapp_mirror", AsyncMock()
    )
    monkeypatch.setattr(
        "orchestrator.runtime_debug_reporting.schedule_terminal_diagnostic",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "orchestrator.runtime_debug_reporting.schedule_failure_report",
        lambda *args, **kwargs: None,
    )


@pytest.mark.asyncio
async def test_busy_claim_waits_in_place_keeping_session_order_and_admission(
    tmp_path, monkeypatch
):
    """A busy writer must not reorder a Session or lose its admission snapshot.

    The real SessionQueue and the real consumer take two requests of one
    Session while another connection holds the writer.  The first request keeps
    its place -- a later request of the same Session cannot overtake it -- and
    both start with the execution choices frozen when they were admitted.
    """

    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from orchestrator import runtime_execution
    from orchestrator.runtime_execution import Execution, SessionQueue

    runtime, database, session, first, item = _busy_claim_runtime(
        tmp_path, name="busy-order"
    )
    second, second_item = _second_same_session_request(runtime, session)
    runtime.queue = SessionQueue()
    runtime._execution_admissions = {
        first.request_id: _frozen_admission("admission-first"),
        second.request_id: _frozen_admission("admission-second"),
    }
    attempts = _count_busy_claims(monkeypatch, runtime)

    created = []

    async def shutdown():
        return None

    async def fake_create_execution(owner, queued_item, frozen):
        created.append((queued_item.request_id, frozen["config"].extra["admission"]))
        return Execution(
            owner=owner,
            session_id=queued_item.session_id,
            signature=str(frozen["config"].extra["admission"]),
            values={
                "config": frozen["config"],
                "backend_manager": SimpleNamespace(shutdown=shutdown),
            },
        )

    monkeypatch.setattr(runtime_execution, "create_execution", fake_create_execution)

    class _TurnReached(Exception):
        pass

    started = []

    async def stop_after_the_claim(_runtime, queued_item, **_kwargs):
        started.append(queued_item.request_id)
        raise _TurnReached("isolated turn boundary")

    monkeypatch.setattr(
        runtime_lifecycle.runtime_workzone, "activate_backend_state", AsyncMock()
    )
    monkeypatch.setattr(
        runtime_lifecycle.runtime_pipeline, "build_turn_prompt", stop_after_the_claim
    )
    monkeypatch.setattr(
        "orchestrator.runtime_media.finish_native_voice_transcript_path", AsyncMock()
    )
    monkeypatch.setattr(
        "orchestrator.frontend_whatsapp_mirror.deliver_whatsapp_mirror", AsyncMock()
    )
    monkeypatch.setattr(
        "orchestrator.runtime_debug_reporting.schedule_terminal_diagnostic",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "orchestrator.runtime_debug_reporting.schedule_failure_report",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(runtime_lifecycle, "BUSY_CLAIM_RETRY_DELAY_SECONDS", 0.02)
    monkeypatch.setattr(runtime_lifecycle, "BUSY_CLAIM_RETRY_BUDGET_SECONDS", 20.0)

    release, holder = _hold_writer(database)
    task = asyncio.create_task(
        runtime_execution.process_sessions(runtime, runtime_lifecycle._process_single_item)
    )
    try:
        await runtime.queue.put(item)
        await runtime.queue.put(second_item)
        await asyncio.wait_for(_wait_until(lambda: len(attempts) >= 1), timeout=20)
        await asyncio.sleep(0.2)
        # The first request holds its Session while it waits, so the second one
        # cannot overtake it and neither turn has started.
        assert started == []
        assert runtime.session_store.get_run(first.run_id)["state"] == "queued"
        assert runtime.session_store.get_run(second.run_id)["state"] == "queued"
        assert [request_id for request_id, _marker in created] == [first.request_id]

        release.set()
        holder.join(10)
        await asyncio.wait_for(_wait_until(lambda: len(started) == 2), timeout=20)
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert started == [first.request_id, second.request_id]
    assert [marker for _request_id, marker in created] == [
        "admission-first",
        "admission-second",
    ]


def _frozen_admission(marker):
    from types import SimpleNamespace

    return {
        "config": SimpleNamespace(active_backend="codex-cli", extra={"admission": marker}),
        "state": {},
        "settings": {"agent_mode": marker},
    }


@pytest.mark.asyncio
async def test_busy_claim_wait_still_fails_after_the_retry_budget(tmp_path, monkeypatch):
    """The in-place wait is bounded: once spent, the previous outcome returns."""

    from orchestrator.session_store import WriteReservationBusy

    runtime, _database, _session, accepted, item = _busy_claim_runtime(
        tmp_path, name="busy-bounded"
    )
    entered = asyncio.Event()
    _patch_busy_claim_turn(monkeypatch, entered=entered)
    monkeypatch.setattr(runtime_lifecycle, "BUSY_CLAIM_RETRY_DELAY_SECONDS", 0.01)
    monkeypatch.setattr(runtime_lifecycle, "BUSY_CLAIM_RETRY_LIMIT", 1)

    def always_busy(*args, **kwargs):
        claims.append(1)
        raise WriteReservationBusy("database is locked")

    claims = []
    monkeypatch.setattr(runtime.session_store, "mark_request_running", always_busy)

    await runtime.queue.put(item)
    await runtime_lifecycle._process_single_item(runtime, await runtime.queue.get())

    # One attempt plus the single retry the limit allows.
    assert len(claims) == 2
    run = runtime.session_store.get_run(accepted.run_id)
    assert run["state"] == "failed"
    terminal = runtime._pending_request_results[item.request_id]
    assert terminal["error_code"] == "RUNTIME_EXCEPTION"
    assert terminal["error_retryable"] is False
    assert not entered.is_set()


@pytest.mark.asyncio
async def test_stop_during_the_busy_claim_wait_never_runs_the_request(
    tmp_path, monkeypatch
):
    """A stop inside the wait must settle the queued Run instead of reviving it."""

    from unittest.mock import AsyncMock

    from orchestrator import runtime_control

    runtime, _database, _session, accepted, item = _busy_claim_runtime(
        tmp_path, name="busy-stop"
    )
    entered = asyncio.Event()
    _patch_busy_claim_turn(monkeypatch, entered=entered)
    monkeypatch.setattr(runtime_lifecycle, "BUSY_CLAIM_RETRY_DELAY_SECONDS", 0.05)
    monkeypatch.setattr(runtime_lifecycle, "BUSY_CLAIM_RETRY_BUDGET_SECONDS", 20.0)
    monkeypatch.setattr(runtime_lifecycle, "BUSY_CLAIM_RETRY_LIMIT", 1000)
    runtime._reply_text = AsyncMock()
    claims = _count_busy_claims(monkeypatch, runtime, fail=True)

    await runtime.queue.put(item)
    dequeued = await runtime.queue.get()
    task = asyncio.create_task(runtime_lifecycle._process_single_item(runtime, dequeued))
    runtime._session_execution_tasks[item.request_id] = task
    await asyncio.wait_for(_wait_until(lambda: len(claims) >= 1), timeout=20)
    assert runtime.session_store.get_run(accepted.run_id)["state"] == "queued"

    message = SimpleNamespace(text="/stop", chat=SimpleNamespace(id=123))
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=123),
        effective_chat=SimpleNamespace(id=123),
        effective_message=message,
        message=message,
    )
    await runtime_control.cmd_stop(runtime, update, SimpleNamespace(args=[]))

    assert task.done()
    assert not entered.is_set()
    assert runtime.session_store.get_run(accepted.run_id)["state"] == "stopped"
    assert runtime._pending_request_results[item.request_id]["interrupt_reason"] == "user_stop"
    attempts_at_stop = len(claims)
    await asyncio.sleep(0.3)
    # The stopped request is not revived by the wait it was in.
    assert len(claims) == attempts_at_stop
    assert not entered.is_set()


@pytest.mark.asyncio
async def test_worker_shutdown_during_the_busy_claim_wait_keeps_the_run_queued(
    tmp_path, monkeypatch
):
    """An ordinary shutdown is not a stop and must not settle the request.

    Shutting the queue processor down cancels the same task without any stop
    marker, so the still-unclaimed Run has to keep the pre-existing wrap-up
    semantics: it stays queued and is admitted again by the next consumer
    instead of being persisted as a terminal user stop.
    """

    from orchestrator import runtime_cancel

    runtime, _database, _session, accepted, item = _busy_claim_runtime(
        tmp_path, name="busy-shutdown"
    )
    entered = asyncio.Event()
    _patch_busy_claim_turn(monkeypatch, entered=entered)
    monkeypatch.setattr(runtime_lifecycle, "BUSY_CLAIM_RETRY_DELAY_SECONDS", 0.05)
    monkeypatch.setattr(runtime_lifecycle, "BUSY_CLAIM_RETRY_BUDGET_SECONDS", 20.0)
    monkeypatch.setattr(runtime_lifecycle, "BUSY_CLAIM_RETRY_LIMIT", 1000)
    real_claim = runtime.session_store.mark_request_running
    claims = _count_busy_claims(monkeypatch, runtime, fail=True)

    await runtime.queue.put(item)
    dequeued = await runtime.queue.get()
    task = asyncio.create_task(runtime_lifecycle._process_single_item(runtime, dequeued))
    runtime._session_execution_tasks[item.request_id] = task
    await asyncio.wait_for(_wait_until(lambda: len(claims) >= 1), timeout=20)
    assert runtime.session_store.get_run(accepted.run_id)["state"] == "queued"
    # The shutdown path cancels the task without asking for a stop.
    assert item.request_id not in runtime_cancel.requested_ids(runtime)
    runtime._session_execution_tasks.pop(item.request_id, None)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    run = runtime.session_store.get_run(accepted.run_id)
    assert run["state"] == "queued"
    assert not runtime_cancel.queued_run_is_terminal(runtime, item)
    # Nothing was published as a terminal result, so no user stop was invented.
    assert item.request_id not in runtime._pending_request_results
    assert not entered.is_set()
    attempts_at_shutdown = len(claims)
    await asyncio.sleep(0.3)
    assert len(claims) == attempts_at_shutdown

    # The next consumer serves it: the request is still admissible, not lost.
    monkeypatch.setattr(runtime.session_store, "mark_request_running", real_claim)
    entered.clear()

    class _TurnReached(Exception):
        pass

    async def enter_and_stop(_runtime, _queued_item, **_kwargs):
        entered.set()
        raise _TurnReached("isolated turn boundary")

    monkeypatch.setattr(
        runtime_lifecycle.runtime_pipeline, "build_turn_prompt", enter_and_stop
    )
    try:
        await runtime_lifecycle._process_single_item(runtime, dequeued)
    except Exception:
        pass
    assert entered.is_set()

# HASHI-Fingerprint: hfp_7c7ded90214648f9b4496e38aac39a17

@pytest.mark.asyncio
async def test_oneway_silent_completion_finishes_durable_run_as_completed(
    tmp_path, monkeypatch
):
    from types import MethodType

    from adapters.base import BackendResponse
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
    from orchestrator.request_activity import RequestActivityStore
    from orchestrator.session_store import SessionStore
    from tests.test_runtime_pipeline import _item, _runtime

    runtime = _runtime()
    database = tmp_path / "sessions.sqlite3"
    runtime.session_store = SessionStore(database, instance_id="HASHI1")
    session = runtime.session_store.create_session(
        owner_id="owner", agent_id=runtime.name, title="one-way"
    )
    accepted = runtime.session_store.accept_run(
        session_id=session["session_id"],
        owner_id="owner",
        agent_id=runtime.name,
        request_id="req-oneway",
        text="HChat one-way notice: do the work, no reply expected",
        source="session-api",
        idempotency_key="oneway",
    )
    fencing_token = runtime.session_store.mark_request_running(
        accepted.request_id,
        worker_id="test-worker",
    )
    item = _item(
        request_id=accepted.request_id,
        session_id=session["session_id"],
        run_id=accepted.run_id,
        owner_id="owner",
        source="session-api",
        session_surface="workbench",
        session_channel_key="default",
        silent=True,
        fencing_token=fencing_token,
        request_metadata={"_hchat_context": {"reply_policy": "no_reply"}},
    )
    runtime.request_activity = RequestActivityStore()
    runtime.request_activity.start(item.request_id)
    runtime._request_listeners = {}
    runtime._pending_request_results = {}
    runtime._notify_request_listeners = MethodType(
        FlexibleAgentRuntime._notify_request_listeners, runtime
    )
    monkeypatch.setattr(
        "orchestrator.runtime_debug_reporting.schedule_terminal_diagnostic",
        lambda *args, **kwargs: None,
    )
    failures = []
    monkeypatch.setattr(
        "orchestrator.runtime_debug_reporting.schedule_failure_report",
        lambda *args, **kwargs: failures.append(args),
    )
    response = BackendResponse(
        text="",
        duration_ms=1,
        is_success=False,
        error="Codex CLI completed without a final assistant message.",
        error_code="PROVIDER_EMPTY_RESPONSE",
        http_status=502,
        stream_metadata={"completion_without_content": True},
    )

    settled = runtime_lifecycle.runtime_pipeline.oneway_silent_completion_response(
        item, response
    )
    assert settled is not None
    await runtime_lifecycle.runtime_pipeline.handle_oneway_silent_completion(
        runtime, item, settled
    )

    run = runtime.session_store.get_run(accepted.run_id)
    activity = runtime.request_activity.poll(item.request_id)
    assert run["state"] == "completed"
    assert activity["terminal"] is True
    assert activity["state"] == "completed"
    assert failures == []
