"""The slash-command menu must not be forbidden on an instance with no owner.

Field evidence (hub/guest instance, HASHI4 member ``learner``): the Workbench
proxy's ``POST /api/agents/learner/command`` answered
``403 command_menu_forbidden`` for ``/help``. Such an instance has no Telegram
owner (``authorized_id`` is 0), so the bridge's owner/scoped-user comparison can
never succeed, while every other runtime gate treats "no owner" as "the
owner-only checks do not apply".
"""

import asyncio
from types import SimpleNamespace

import pytest

from orchestrator import command_interaction_bridge as bridge


def _runtime(authorized_id, allowed=False):
    return SimpleNamespace(
        global_config=SimpleNamespace(authorized_id=authorized_id),
        _is_authorized_user=lambda _uid: allowed,
    )


@pytest.fixture(autouse=True)
def _stubs(monkeypatch):
    monkeypatch.setattr(
        bridge, "_catalogue", lambda _runtime, _locale: {"ok": True, "commands": [{"name": "help"}]}
    )
    monkeypatch.setattr(bridge, "validate_operation", lambda _payload: None)
    monkeypatch.setattr(bridge, "_request_locale", lambda _runtime, _payload, _actor: "en")


def _dispatch(runtime, actor_id):
    payload = {"op": "catalogue", "client_id": "workbench"}
    metadata = {"actor_id": actor_id}
    return asyncio.run(bridge.dispatch_command_interaction(runtime, payload, metadata))


def _denied(result):
    return result["ok"] is False and result.get("error_code") == "command_menu_forbidden"


def test_no_owner_allows_the_placeholder_actor():
    assert _dispatch(_runtime(0), 0)["ok"] is True


def test_no_owner_allows_an_absent_actor():
    assert _dispatch(_runtime(None), None)["ok"] is True


def test_configured_owner_still_rejects_another_actor():
    result = _dispatch(_runtime(12345), 0)
    assert _denied(result), result
    assert result.get("http_status") == 403


def test_configured_owner_still_rejects_a_scoped_denial():
    assert _denied(_dispatch(_runtime(12345), 12345))


def test_configured_owner_allows_the_matching_actor():
    assert _dispatch(_runtime(12345, allowed=True), 12345)["ok"] is True