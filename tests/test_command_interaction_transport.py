"""Worker-owned command menu transport over the existing runtime.slash RPC."""
from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from orchestrator.admin_local_testing import (
    execute_local_command,
    try_execute_slash_command_text,
)
from orchestrator.command_interaction_transport import TRANSPORT_PREFIX
from orchestrator.function_generation import build_source_manifest

ROOT = Path(__file__).resolve().parents[1]


def _wire(op: str = "catalogue", **extra) -> str:
    payload = {
        "version": 1,
        "op": op,
        "client_id": "clientabcdefghijk",
        "request_id": "requestabcdefghijkl",
        "ui_locale": "zh-CN",
        "connection_binding": "bindingabcdefghijk",
        **extra,
    }
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).decode("ascii").rstrip("=")
    return TRANSPORT_PREFIX + encoded


def _runtime():
    return NS(
        name="agent",
        global_config=NS(
            authorized_id=7,
            instance_id="HASHI1",
            deployment_profile="personal",
        ),
        _is_authorized_user=lambda actor: actor == 7,
    )


@pytest.mark.asyncio
async def test_command_transport_targets_selected_session_and_rejects_stale_generation(monkeypatch):
    observed = []
    resolved = []

    def current(runtime, **kwargs):
        resolved.append(kwargs)
        return {"session_id": "session-selected-b", "context_generation": 4}

    async def dispatch(runtime, payload, metadata):
        observed.append(metadata)
        return {"ok": True, "command_ui_version": 2, "messages": []}

    monkeypatch.setattr("orchestrator.runtime_session.current_session", current)
    monkeypatch.setattr("orchestrator.command_interaction_bridge.dispatch_command_interaction", dispatch)
    result = await try_execute_slash_command_text(
        _runtime(), _wire("open", command="/stop", session_id="session-selected-b", context_generation=4),
        source_channel="workbench_api",
    )
    assert result["ok"] is True
    assert resolved[0]["explicit_session_id"] == "session-selected-b"
    assert observed[0]["session_id"] == "session-selected-b"
    result = await try_execute_slash_command_text(
        _runtime(), _wire("open", command="/stop", session_id="session-selected-b", context_generation=3),
        source_channel="workbench_api",
    )
    assert result["ok"] is False
    assert len(observed) == 1


@pytest.mark.asyncio
async def test_new_owner_is_used_without_restarting_the_worker(tmp_path, monkeypatch):
    from types import MethodType
    from orchestrator.config_json import write_config_json
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
    from orchestrator.telegram_access import TelegramAccessService

    config_path, secrets_path = tmp_path / "agents.json", tmp_path / "secrets.json"
    write_config_json(config_path, {
        "global": {"authorized_id": 0, "owner_scope_id": "user:0"},
        "agents": [{"name": "agent"}],
    })
    write_config_json(secrets_path, {})
    runtime = _runtime()
    runtime.global_config.authorized_id = 0
    runtime.global_config.owner_scope_id = "user:0"
    runtime.global_config.config_path = config_path
    runtime.global_config.secrets_path = secrets_path
    runtime._authorized_telegram_ids = (0,)
    runtime._is_authorized_user = MethodType(FlexibleAgentRuntime._is_authorized_user, runtime)
    users = TelegramAccessService(config_path=config_path, secrets_path=secrets_path)
    state = users.status("agent")
    users.change("agent", expected_revision=state["revision"],
                 scope="global", action="add", user_id="7")
    monkeypatch.setattr("orchestrator.command_interaction_bridge._catalogue",
                        lambda _runtime, _locale: {"ok": True, "commands": [{"name": "reboot"}]})

    result = await try_execute_slash_command_text(
        runtime, _wire(), source_channel="workbench_api",
    )
    assert result["ok"] is True
    assert runtime.global_config.authorized_id == 7
    assert runtime.global_config.owner_scope_id == "user:0"

    config_path.write_text("{broken", encoding="utf-8")
    denied = await try_execute_slash_command_text(
        runtime, _wire(), source_channel="workbench_api",
    )
    assert denied["ok"] is False
    assert denied["error_code"] == "command_menu_forbidden"


@pytest.mark.asyncio
async def test_existing_runtime_slash_entry_dispatches_menu_inside_worker(monkeypatch):
    observed = []

    async def dispatch(runtime, payload, metadata):
        observed.append((runtime, payload, metadata))
        return {"ok": True, "command_ui_version": 1, "commands": []}

    monkeypatch.setattr(
        "orchestrator.command_interaction_bridge.dispatch_command_interaction",
        dispatch,
    )
    result = await try_execute_slash_command_text(
        _runtime(), _wire(), source_channel="workbench_api"
    )

    assert result == {"ok": True, "command_ui_version": 1, "commands": []}
    assert observed[0][1]["op"] == "catalogue"
    assert observed[0][2] == {
        "actor_id": 7,
        "instance_id": "HASHI1",
        "session_surface": "workbench",
        "session_channel_key": "default",
        "connection_binding": "bindingabcdefghijk",
    }


@pytest.mark.asyncio
async def test_long_sys_command_crosses_workbench_transport_losslessly(monkeypatch):
    observed = []
    prompt = "word  " * 6000 + "\nfinal line"
    command = f"/sys 5 save {prompt}"

    async def dispatch(runtime, payload, metadata):
        observed.append(payload["command"])
        return {"ok": True, "command_ui_version": 2, "messages": []}

    monkeypatch.setattr(
        "orchestrator.command_interaction_bridge.dispatch_command_interaction",
        dispatch,
    )
    result = await try_execute_slash_command_text(
        _runtime(), _wire("open", command=command), source_channel="workbench_api"
    )

    assert result["ok"] is True
    assert observed == [command]


@pytest.mark.asyncio
async def test_unchanged_shared_command_path_routes_to_rebooted_worker(monkeypatch):
    worker = _runtime()

    async def dispatch(runtime, payload, metadata):
        return {"ok": True, "command_ui_version": 1, "commands": [payload["op"]]}

    monkeypatch.setattr(
        "orchestrator.command_interaction_bridge.dispatch_command_interaction",
        dispatch,
    )

    class ExistingProxy:
        is_function_worker_proxy = True

        async def execute_slash_command(self, text, **kwargs):
            return await try_execute_slash_command_text(worker, text, **kwargs)

    result = await execute_local_command(ExistingProxy(), _wire())

    assert result == {
        "ok": True,
        "command_ui_version": 1,
        "commands": ["catalogue"],
    }


@pytest.mark.asyncio
async def test_busy_worker_accepts_fc_command_with_canonical_session(monkeypatch):
    observed = []

    async def dispatch(runtime, payload, metadata):
        observed.append(metadata)
        return {"ok": True, "command_ui_version": 1, "messages": []}

    monkeypatch.setattr(
        "orchestrator.command_interaction_bridge.dispatch_command_interaction",
        dispatch,
    )
    monkeypatch.setattr(
        "orchestrator.runtime_session.current_session",
        lambda runtime, **kwargs: {
            "session_id": "canonical-session",
            "context_generation": 4,
        },
    )
    monkeypatch.setattr("orchestrator.runtime_session.owner_id", lambda runtime: "canonical-owner")

    runtime = _runtime()
    runtime.is_generating = True

    result = await try_execute_slash_command_text(
        runtime, _wire("open", command="/model"), source_channel="workbench_api"
    )

    assert result["ok"] is True
    assert runtime.is_generating is True
    assert observed[0]["owner_id"] == "canonical-owner"
    assert observed[0]["session_id"] == "canonical-session"
    assert observed[0]["context_generation"] == 4
    assert observed[0]["_durable_command_invocation"] is True
    assert observed[0]["connector_id"] == "workbench"
    assert observed[0]["ingress_transport"] == "workbench-command-ui"


@pytest.mark.asyncio
async def test_reserved_transport_is_rejected_outside_workbench_ingress(monkeypatch):
    called = False

    async def dispatch(*args):
        nonlocal called
        called = True

    monkeypatch.setattr(
        "orchestrator.command_interaction_bridge.dispatch_command_interaction",
        dispatch,
    )
    result = await try_execute_slash_command_text(
        _runtime(), _wire(), source_channel="telegram"
    )

    assert result["error_code"] == "command_menu_forbidden"
    assert result["http_status"] == 403
    assert called is False


@pytest.mark.asyncio
async def test_transport_rejects_forged_fields_before_dispatch(monkeypatch):
    called = False

    async def dispatch(*args):
        nonlocal called
        called = True

    monkeypatch.setattr(
        "orchestrator.command_interaction_bridge.dispatch_command_interaction",
        dispatch,
    )
    result = await try_execute_slash_command_text(
        _runtime(), _wire(actor_id=999), source_channel="workbench_api"
    )

    assert result["error_code"] == "command_menu_request_invalid"
    assert called is False


@pytest.mark.asyncio
async def test_plain_non_slash_text_keeps_existing_noop_behavior():
    assert await try_execute_slash_command_text(_runtime(), "hello") is None


def test_agent_reboot_generation_contains_complete_menu_transport():
    manifest = build_source_manifest(
        ["orchestrator.admin_local_testing"],
        code_root=ROOT,
    )
    assert {
        "orchestrator.command_interaction_transport",
        "orchestrator.command_interaction_bridge",
        "orchestrator.command_interactions",
    } <= set(manifest.module_names)


@pytest.mark.asyncio
async def test_transport_decodes_ephemeral_and_rejects_non_boolean(monkeypatch):
    observed = []

    def current(runtime, **kwargs):
        return {"session_id": "session-ephemeral", "context_generation": 1}

    async def dispatch(runtime, payload, metadata):
        observed.append(payload)
        return {"ok": True, "command_ui_version": 2, "messages": []}

    monkeypatch.setattr("orchestrator.runtime_session.current_session", current)
    monkeypatch.setattr(
        "orchestrator.command_interaction_bridge.dispatch_command_interaction",
        dispatch,
    )

    ok_res = await try_execute_slash_command_text(
        _runtime(),
        _wire(op="open", command="/translate", ephemeral=True),
        source_channel="workbench_api",
    )
    assert ok_res["ok"] is True
    assert observed == [
        {
            "version": 1,
            "op": "open",
            "client_id": "clientabcdefghijk",
            "request_id": "requestabcdefghijkl",
            "ui_locale": "zh-CN",
            "command": "/translate",
            "ephemeral": True,
        }
    ]

    bad_res = await try_execute_slash_command_text(
        _runtime(),
        _wire(op="open", command="/translate", ephemeral="true"),
        source_channel="workbench_api",
    )
    assert bad_res["ok"] is False
    assert bad_res["error_code"] == "command_menu_request_invalid"


@pytest.mark.asyncio
async def test_ephemeral_translate_popup_skips_transcript_while_manual_keeps_it(tmp_path):
    from orchestrator import runtime_session
    from orchestrator.translate_manager import TranslateManager
    from orchestrator.translate_settings import callback as translate_callback
    from orchestrator.translate_settings import command as translate_command

    owner_id = "owner-translate"

    class _TranslateRuntime:
        def __init__(self):
            self.name = "lanlan"
            self.workspace_dir = tmp_path / "workspace"
            self.workspace_dir.mkdir(parents=True, exist_ok=True)
            self.global_config = NS(
                authorized_id=7,
                instance_id="SPARK",
                deployment_profile="personal",
                project_root=tmp_path,
            )
            self.translate_manager = TranslateManager(self.workspace_dir)

        def _is_authorized_user(self, actor):
            return actor == 7

        def _is_command_allowed(self, command):
            return command == "translate"

        async def _reply_text(self, update, text, **kwargs):
            return await update.message.reply_text(text, **kwargs)

        async def cmd_translate(self, update, context):
            return await translate_command(self, update, context)

        async def callback_translate(self, update, context):
            return await translate_callback(self, update, context)

    runtime = _TranslateRuntime()
    store = runtime_session.ensure_store(runtime)
    owner_id = runtime_session.owner_id(runtime)
    session = runtime_session.current_session(
        runtime,
        surface="workbench",
        channel_key="default",
    )
    session_id = session["session_id"]
    meta = {"_hashi_owner_id": owner_id, "owner_id": owner_id}

    # 1. Ephemeral open (/translate from TranslationSetup popup)
    open_wire = _wire(
        op="open",
        command="/translate",
        request_id="ephemopenreqabcdef1",
        ephemeral=True,
    )
    open_res = await try_execute_slash_command_text(
        runtime, open_wire, source_channel="workbench_api", session_metadata=meta
    )
    assert open_res["ok"] is True
    menu = open_res["messages"][-1]["command_ui"]
    assert menu["menu_id"]
    assert store.messages(session_id, owner_id=owner_id) == []

    # Idempotent replay of the exact same ephemeral open request returns replay & still writes no messages
    replay_res = await try_execute_slash_command_text(
        runtime, open_wire, source_channel="workbench_api", session_metadata=meta
    )
    assert replay_res["ok"] is True
    assert replay_res["command_event_id"] == open_res["command_event_id"]
    assert store.messages(session_id, owner_id=owner_id) == []

    # 2. Ephemeral act (switch direction inside popup)
    buttons = [btn for row in menu["rows"] for btn in row]
    zh_en_btn = next(b for b in buttons if "中文 → 英语" in b["text"])
    act_res = await try_execute_slash_command_text(
        runtime,
        _wire(
            op="act",
            menu_id=menu["menu_id"],
            revision=menu["revision"],
            button_id=zh_en_btn["button_id"],
            request_id="ephemactreqabcdef2",
            ephemeral=True,
        ),
        source_channel="workbench_api",
        session_metadata=meta,
    )
    assert act_res["ok"] is True
    act_buttons = [
        btn["text"] for row in act_res["messages"][-1]["command_ui"]["rows"] for btn in row
    ]
    assert "✓ 中文 → 英语" in act_buttons
    assert store.messages(session_id, owner_id=owner_id) == []

    # 3. Ephemeral refresh
    refresh_res = await try_execute_slash_command_text(
        runtime,
        _wire(
            op="open",
            command="/translate",
            request_id="ephemrefreshabcdef3",
            ephemeral=True,
        ),
        source_channel="workbench_api",
        session_metadata=meta,
    )
    assert refresh_res["ok"] is True
    assert store.messages(session_id, owner_id=owner_id) == []

    # Audit events were still recorded in SessionStore
    events = store.events(session_id, owner_id=owner_id)
    assert any(ev["kind"] == "frontend.command_result" for ev in events)

    # 4. Manual (non-ephemeral) /translate keeps original transcript persistence
    manual_res = await try_execute_slash_command_text(
        runtime,
        _wire(
            op="open",
            command="/translate",
            request_id="manualopenreqabcd4",
        ),
        source_channel="workbench_api",
        session_metadata=meta,
    )
    assert manual_res["ok"] is True
    msgs = store.messages(session_id, owner_id=owner_id)
    roles = [m["role"] for m in msgs]
    assert "user" in roles and "assistant" in roles
