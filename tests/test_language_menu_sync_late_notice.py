from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from orchestrator import runtime_command_binding, telegram_silent, ui_language
from orchestrator.admin_local_testing import (
    _CaptureStore,
    _FakeUpdate,
    _PublishingCapture,
    execute_local_command,
)
from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
from orchestrator.session_store import SessionStore

OWNER = "user:42"


def _bind(runtime, name: str) -> None:
    setattr(runtime, name, getattr(FlexibleAgentRuntime, name).__get__(runtime, type(runtime)))


def _runtime(tmp_path) -> SimpleNamespace:
    home = tmp_path / "agent"
    home.mkdir(exist_ok=True)
    store = SessionStore(tmp_path / "state" / "sessions.sqlite3", instance_id="HASHI7")
    runtime = SimpleNamespace(
        name="zelda",
        workspace_dir=home,
        telegram_connected=False,
        is_function_worker_proxy=False,
        telegram_logger=logging.getLogger("test.telegram"),
        logger=logging.getLogger("test.runtime"),
        global_config=SimpleNamespace(
            authorized_id=42,
            authorized_user_id=42,
            instance_id="HASHI7",
            bridge_home=home,
            project_root=home,
        ),
        session_store=store,
    )
    runtime.orchestrator = SimpleNamespace(runtimes=[runtime])
    runtime._is_authorized_user = lambda actor: actor == 42
    for name in (
        "_reply_text",
        "cmd_language",
        "_schedule_language_menu_sync",
        "_language_menu_text",
        "_language_keyboard",
        "_apply_ui_language",
    ):
        _bind(runtime, name)
    return runtime


def _partial_failure(monkeypatch, codes=("request_timeout", "request_timeout")):
    async def sync(_runtime, *, chat_id, locale):
        return runtime_command_binding.CommandMenuSyncResult(
            3, 1, tuple({"code": code} for code in codes)
        )

    monkeypatch.setattr(runtime_command_binding, "sync_user_command_menus", sync)


def _session(runtime):
    return runtime.session_store.create_session(owner_id=OWNER, agent_id="zelda")


def _metadata(session):
    return {
        "_hashi_owner_id": OWNER,
        "session_surface": "workbench",
        "session_channel_key": "default",
        "session_id": session["session_id"],
    }


@pytest.mark.asyncio
async def test_background_menu_sync_failure_reaches_the_original_session(
    tmp_path, monkeypatch
) -> None:
    _partial_failure(monkeypatch)
    runtime = _runtime(tmp_path)
    session = _session(runtime)

    result = await execute_local_command(
        runtime,
        "/language zh-CN",
        source_channel="workbench_api",
        session_metadata=_metadata(session),
        capture_store=_CaptureStore(messages=[]),
    )

    assert result["ok"] is True
    assert ui_language.saved_user_locales(runtime) == {"42": "zh-CN"}

    tasks = tuple(runtime._language_menu_sync_tasks)
    assert len(tasks) == 1
    await asyncio.gather(*tasks)

    rows = runtime.session_store.messages(session["session_id"], owner_id=OWNER)
    warnings = [row for row in rows if str(row.get("text", "")).startswith("⚠️")]
    assert len(warnings) == 1, rows
    assert "language.menu_sync" not in warnings[0]["text"]
    assert "菜单同步超时" in warnings[0]["text"]


@pytest.mark.asyncio
async def test_late_notice_after_the_command_returns_is_published_once(
    tmp_path, monkeypatch
) -> None:
    _partial_failure(monkeypatch)
    runtime = _runtime(tmp_path)
    session = _session(runtime)
    store = _CaptureStore(messages=[])
    update = _FakeUpdate(42, 42, store, "/language", session_metadata=_metadata(session))
    capture = _PublishingCapture(runtime, store, update)
    update.message._store = capture
    update._hashi_local_command_capture = capture
    capture.active = False

    await runtime._reply_text(update, "⚠️ late notice", _late_publication_id="stable-id")
    await runtime._reply_text(update, "⚠️ late notice", _late_publication_id="stable-id")

    rows = runtime.session_store.messages(session["session_id"], owner_id=OWNER)
    assert [row["text"] for row in rows] == ["⚠️ late notice"]
    assert store.messages == []


@pytest.mark.asyncio
async def test_closed_capture_still_refuses_synchronous_output(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    session = _session(runtime)
    store = _CaptureStore(messages=[])
    update = _FakeUpdate(42, 42, store, "/language", session_metadata=_metadata(session))
    capture = _PublishingCapture(runtime, store, update)
    update._hashi_local_command_capture = capture
    capture.active = False

    with pytest.raises(RuntimeError):
        await capture.capture_send(42, "too late")


@pytest.mark.asyncio
async def test_native_reply_path_is_unaffected_by_a_late_local_notice(
    tmp_path, monkeypatch
) -> None:
    runtime = _runtime(tmp_path)
    session = _session(runtime)
    monkeypatch.setattr(telegram_silent, "suppressed", lambda _runtime: True)
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=42),
        effective_chat=SimpleNamespace(id=42),
        _hashi_session_id=session["session_id"],
        _hashi_session_surface="telegram",
        _hashi_session_channel_key="42",
        _hashi_session_owner_id=OWNER,
        message=SimpleNamespace(reply_text=None),
    )

    assert await runtime._reply_text(update, "native reply") is None
    assert runtime.session_store.messages(session["session_id"], owner_id=OWNER) == []


@pytest.mark.asyncio
async def test_backend_api_command_without_session_id_keeps_its_late_notice(
    tmp_path, monkeypatch
) -> None:
    """The compat entry passes no session id; a primary switch must not reroute it."""

    runtime = _runtime(tmp_path)
    store = runtime.session_store
    first = store.resolve_primary_session(owner_id=OWNER, agent_id="zelda", establish=True)
    second = store.create_session(owner_id=OWNER, agent_id="zelda")
    started = asyncio.Event()
    release = asyncio.Event()

    async def sync(_runtime, *, chat_id, locale):
        started.set()
        await release.wait()
        # The user moves the shared main conversation while the sync is running.
        store.bind_channel(
            owner_id=OWNER,
            agent_id="zelda",
            surface="conversation",
            channel_key="main",
            session_id=second["session_id"],
        )
        return runtime_command_binding.CommandMenuSyncResult(
            3, 1, ({"code": "request_timeout"}, {"code": "request_timeout"})
        )

    monkeypatch.setattr(runtime_command_binding, "sync_user_command_menus", sync)

    result = await execute_local_command(
        runtime,
        "/language zh-CN",
        source_channel="workbench_api",
        session_metadata={
            "_hashi_owner_id": OWNER,
            "connector_id": "backend_api",
            "fc_compatibility_adapter_id": "backend_api.admin_command",
        },
        capture_store=_CaptureStore(messages=[]),
    )

    assert result["ok"] is True
    assert ui_language.saved_user_locales(runtime) == {"42": "zh-CN"}
    await asyncio.wait_for(started.wait(), timeout=5)
    # The command already returned: the background sync is still blocked.
    assert not release.is_set()

    release.set()
    await asyncio.gather(*tuple(runtime._language_menu_sync_tasks))
    assert (
        store.resolve_primary_session(owner_id=OWNER, agent_id="zelda")["session_id"]
        == second["session_id"]
    )

    def warnings(session_id):
        return [
            row
            for row in store.messages(session_id, owner_id=OWNER)
            if str(row.get("text", "")).startswith("\u26a0")
        ]

    assert len(warnings(first["session_id"])) == 1
    assert warnings(second["session_id"]) == []


@pytest.mark.asyncio
async def test_backend_api_late_notice_does_not_cross_a_fresh_generation(
    tmp_path, monkeypatch, caplog
) -> None:
    """A /fresh keeps the session id, so the generation fence must hold."""

    runtime = _runtime(tmp_path)
    store = runtime.session_store
    primary = store.resolve_primary_session(owner_id=OWNER, agent_id="zelda", establish=True)
    session_id = primary["session_id"]
    started = asyncio.Event()
    release = asyncio.Event()

    async def sync(_runtime, *, chat_id, locale):
        started.set()
        await release.wait()
        return runtime_command_binding.CommandMenuSyncResult(
            3, 1, ({"code": "request_timeout"}, {"code": "request_timeout"})
        )

    monkeypatch.setattr(runtime_command_binding, "sync_user_command_menus", sync)

    result = await execute_local_command(
        runtime,
        "/language zh-CN",
        source_channel="workbench_api",
        session_metadata={
            "_hashi_owner_id": OWNER,
            "connector_id": "backend_api",
            "fc_compatibility_adapter_id": "backend_api.admin_command",
        },
        capture_store=_CaptureStore(messages=[]),
    )

    assert result["ok"] is True
    await asyncio.wait_for(started.wait(), timeout=5)

    # /fresh keeps the session id and only advances the context generation.
    fresh = store.start_fresh_generation(session_id, reason="user_fresh")
    assert fresh["context_generation"] == 2

    with caplog.at_level(logging.WARNING):
        release.set()
        await asyncio.gather(
            *tuple(runtime._language_menu_sync_tasks), return_exceptions=True
        )
        await asyncio.sleep(0)

    rows = store.messages(session_id, owner_id=OWNER)
    # The command's own output stays in the context it was published in, and
    # the late warning never enters the fresh context.
    assert [row["context_generation"] for row in rows] == [1]
    assert not [row for row in rows if str(row.get("text", "")).startswith("\u26a0")]
    # The refusal is recorded rather than left as an unretrieved task error.
    assert any(
        "session context changed" in record.getMessage() for record in caplog.records
    ), [record.getMessage() for record in caplog.records]


@pytest.mark.asyncio
async def test_late_notice_follows_the_published_session_not_the_primary(
    tmp_path,
) -> None:
    runtime = _runtime(tmp_path)
    store = runtime.session_store
    first = store.resolve_primary_session(owner_id=OWNER, agent_id="zelda", establish=True)
    second = store.create_session(owner_id=OWNER, agent_id="zelda")
    update = _FakeUpdate(
        42,
        42,
        _CaptureStore(messages=[]),
        "/language",
        session_metadata={
            "_hashi_owner_id": OWNER,
            "session_surface": "workbench",
            "session_channel_key": "default",
        },
    )
    capture = _PublishingCapture(runtime, update.message._store, update)
    update.message._store = capture
    update._hashi_local_command_capture = capture

    await capture.capture_send(42, "menu saved")
    capture.active = False
    store.bind_channel(
        owner_id=OWNER,
        agent_id="zelda",
        surface="conversation",
        channel_key="main",
        session_id=second["session_id"],
    )

    await runtime._reply_text(update, "\u26a0 late", _late_publication_id="late-1")
    await runtime._reply_text(update, "\u26a0 late", _late_publication_id="late-1")

    assert [row["text"] for row in store.messages(first["session_id"], owner_id=OWNER)] == [
        "menu saved",
        "\u26a0 late",
    ]
    assert store.messages(second["session_id"], owner_id=OWNER) == []


@pytest.mark.asyncio
async def test_background_failure_is_retrieved_and_logged(tmp_path, monkeypatch, caplog) -> None:
    async def sync(_runtime, *, chat_id, locale):
        raise RuntimeError("telegram menu endpoint exploded")

    monkeypatch.setattr(runtime_command_binding, "sync_user_command_menus", sync)
    runtime = _runtime(tmp_path)
    update = _FakeUpdate(42, 42, _CaptureStore(messages=[]), "/language", session_metadata={})

    with caplog.at_level(logging.WARNING):
        runtime._schedule_language_menu_sync(update, chat_id=42, locale="zh-CN")
        pending = tuple(runtime._language_menu_sync_tasks)
        for _ in range(200):
            if all(task.done() for task in pending):
                break
            await asyncio.sleep(0.01)

    # The exception is retrieved by the done callback instead of being left
    # unretrieved on a detached task.
    assert [type(task.exception()).__name__ for task in pending] == ["RuntimeError"]

    assert any(
        "language menu sync" in record.getMessage().casefold()
        and "telegram menu endpoint exploded" in record.getMessage()
        for record in caplog.records
    ), [record.getMessage() for record in caplog.records]
    assert runtime._language_menu_sync_tasks == set()
# HASHI-Fingerprint: hfp_ccf85e5efb734ac188a9572475235d6e
