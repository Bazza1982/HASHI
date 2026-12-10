"""The verified /model button callback must switch the model on a no-owner instance.

On an instance without an owner (``authorized_id == 0``) the authenticated
Workbench command surface presents the placeholder actor ``0``.  The native
guards (``cmd_model`` / ``callback_model``) consult
``runtime._is_authorized_user`` and *silently return* when it says no, so the
button click answers ``ok: true`` while the model never changes.  The surface
marker therefore has to cover the verified button action (``op="act"``), not
only the menu open.

What is real here: the bridge entry (``dispatch_command_interaction``), the
surface marker placement, the real callback binding table (``_resolve``),
``FlexibleAgentRuntime._is_authorized_user`` and
``runtime_model_selection.set_backend_model`` (the actual switch).  What is
stubbed: the menu store plumbing (``perform_action`` is replaced by a fake that
resolves the real binding and calls the handler with the same
``(update, context)`` contract the native branch uses) and the model catalogue
lookups the switch needs.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import orchestrator.runtime_model_selection as model_selection
from orchestrator import command_interaction_bridge as bridge
from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
from orchestrator.native_command_scope import on_native_command_surface

runtime_holder: list = [None]

CLIENT_ID = "client_0000000001"
REQUEST_ID = "request_000000001"
MENU_ID = "menu_000000000001"
BUTTON_ID = "button_000000001"


def _runtime(*, authorized_id: int) -> FlexibleAgentRuntime:
    runtime = object.__new__(FlexibleAgentRuntime)
    runtime.name = "qa_grace"
    runtime.config = SimpleNamespace(
        extra={},
        type="flex",
        active_backend="her-v3",
        model="old-model",
        allowed_backends=["her-v3"],
    )
    runtime.global_config = SimpleNamespace(authorized_id=authorized_id)
    runtime._authorized_telegram_ids = set()
    runtime._telegram_scoped_access_enabled = True
    runtime._local_admin_lock = asyncio.Lock()
    runtime._get_backend_cfg = lambda engine: None
    runtime._get_available_models_for = lambda *a, **k: ["new-model"]
    runtime.persist_state = lambda *a, **k: None
    backend = SimpleNamespace(config=SimpleNamespace(model="old-model"), effort=None)
    backend.persist_state = lambda *a, **k: None
    runtime.backend_manager = SimpleNamespace(current_backend=backend, backends={})

    async def callback_model(update, context):
        query = update.callback_query
        if not runtime._is_authorized_user(query.from_user.id):
            return
        model_selection.set_backend_model(runtime, "her-v3", "new-model")

    runtime.callback_model = callback_model
    return runtime


def _payload() -> dict:
    return {
        "version": 1,
        "op": "act",
        "client_id": CLIENT_ID,
        "request_id": REQUEST_ID,
        "menu_id": MENU_ID,
        "revision": 1,
        "button_id": BUTTON_ID,
    }


def _metadata(actor: int = 0) -> dict:
    return {
        "actor_id": actor,
        "source_channel": "workbench_command_ui_callback",
        "session_id": "session-1",
        "connection_binding": "binding-1",
        "instance_id": "instance-1",
        "context_generation": 1,
        "owner_id": "owner-1",
    }


async def _noop(*args, **kwargs):
    return None


def _install_fake_perform_action(monkeypatch, seen: list[bool] | None = None) -> list[bool]:
    """Install the fake action and hand back the list it records into.

    Every case gets its own list, so no assertion depends on what an earlier
    test left behind.
    """

    seen = [] if seen is None else seen

    async def fake_perform_action(
        store, binding, payload, capture, *, actor_id, authorize, invoke
    ):
        seen.append(on_native_command_surface())
        resolved = bridge._resolve(runtime_holder[0], "model:select:new-model")
        assert resolved is not None, "the real binding table must resolve the model callback"
        update = SimpleNamespace(
            callback_query=SimpleNamespace(
                from_user=SimpleNamespace(id=actor_id),
                data="model:select:new-model",
                answer=_noop,
                edit_message_text=_noop,
            ),
            effective_user=SimpleNamespace(id=actor_id),
        )
        _, callback, dynamic, method_name = resolved
        assert dynamic is False
        handled = await callback(update, None)
        return {"ok": True, "messages": list(capture.messages), "result": handled}

    monkeypatch.setattr(bridge, "perform_action", fake_perform_action)
    return seen


def test_the_model_callback_guard_still_rejects_without_the_marker() -> None:
    runtime = _runtime(authorized_id=0)

    assert runtime._is_authorized_user(0) is False
    assert on_native_command_surface() is False


def test_a_verified_model_button_action_switches_the_model(monkeypatch) -> None:
    model_selection.model_write_denial = lambda rt: None
    model_selection.model_is_allowed = lambda *a, **k: True
    runtime = _runtime(authorized_id=0)
    runtime_holder[0] = runtime
    surface_seen = _install_fake_perform_action(monkeypatch)

    result = asyncio.run(
        bridge.dispatch_command_interaction(runtime, _payload(), _metadata())
    )

    assert surface_seen == [True], "the verified button action must run inside the marker"
    assert runtime.backend_manager.current_backend.config.model == "new-model", (
        "the /model button must actually switch the model"
    )
    # The outer envelope belongs to the faked perform_action path;
    # the switch itself is the assertion above.
    assert isinstance(result, dict)


def test_an_owner_instance_answers_the_callback_with_the_real_403(monkeypatch) -> None:
    """An owner instance refuses the placeholder actor at the entry itself.

    The evidence is the response the operator actually receives, not a marker
    observed by a neighbouring test: the fake callback records into a test-local
    list, so this case passes when it is run on its own.
    """

    model_selection.model_write_denial = lambda rt: None
    model_selection.model_is_allowed = lambda *a, **k: True
    runtime = _runtime(authorized_id=777)
    runtime_holder[0] = runtime
    seen = _install_fake_perform_action(monkeypatch)

    answer = asyncio.run(
        bridge.dispatch_command_interaction(runtime, _payload(), _metadata())
    )

    assert answer["ok"] is False
    assert answer["error_code"] == "command_menu_forbidden"
    assert answer["http_status"] == 403
    assert seen == [], "the owner check must answer before the callback runs"
    assert runtime.backend_manager.current_backend.config.model == "old-model"
