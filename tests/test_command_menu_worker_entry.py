"""The authenticated Workbench -> Worker entry must admit the command menu on an
instance that has no primary user configured.

Round 1 of PR #398 fixed the bridge, but the Worker entry in
``orchestrator/command_interaction_transport.py`` ran the owner/scoped assertion
first, so ``authorized_id == 0`` plus scoped access still answered
``403 command_menu_forbidden`` before the bridge was ever reached.  These cases
drive ``try_execute_slash_command_text`` (the entry the Worker's ``runtime.slash``
RPC calls), not the bridge, so the rejection point itself is covered.
"""
from __future__ import annotations

import base64
import json
from types import SimpleNamespace as NS

import pytest

from orchestrator.admin_local_testing import try_execute_slash_command_text
from orchestrator.command_interaction_transport import TRANSPORT_PREFIX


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


def _ownerless_runtime() -> NS:
    """A hub/guest instance: no primary user, scoped access denies actor 0."""
    return NS(
        name="learner",
        config=NS(config_path=None, extra={}),
        global_config=NS(
            authorized_id=0,
            instance_id="HUB_D510C3",
            deployment_profile="personal",
        ),
        # scoped access only admits the real owner ids; the placeholder 0 is not one
        _is_authorized_user=lambda actor: actor in (424242,),
        is_function_worker_proxy=True,
        supported_commands=lambda: ["help", "status", "model"],
    )


def _owned_runtime(checker) -> NS:
    return NS(
        name="learner",
        config=NS(config_path=None, extra={}),
        global_config=NS(
            authorized_id=7,
            instance_id="HASHI1",
            deployment_profile="personal",
        ),
        _is_authorized_user=checker,
        is_function_worker_proxy=True,
        supported_commands=lambda: ["help", "status", "model"],
    )


@pytest.fixture(autouse=True)
def _catalogue(monkeypatch):
    monkeypatch.setattr(
        "orchestrator.command_interaction_bridge._catalogue",
        lambda _runtime, _locale: {"ok": True, "commands": [{"name": "help"}]},
    )


@pytest.mark.asyncio
async def test_catalogue_over_the_worker_entry_on_an_instance_without_an_owner():
    result = await try_execute_slash_command_text(
        _ownerless_runtime(), _wire(), source_channel="workbench_api",
    )

    assert result["ok"] is True
    assert [row["name"] for row in result["commands"]] == ["help"]


@pytest.mark.asyncio
async def test_help_over_the_worker_entry_on_an_instance_without_an_owner():
    result = await try_execute_slash_command_text(
        _ownerless_runtime(),
        _wire("open", command="/help"),
        source_channel="workbench_api",
    )

    # The command was authorised and entered the invocation stage; the harness
    # has no real command executor, so the remainder may fail -- what must not
    # happen is the 403 that blocked every /help on the guest instance.
    assert result.get("error_code") != "command_menu_forbidden"
    invocation = result.get("command_invocation") or {}
    assert invocation.get("command") == "help"
    assert invocation.get("authorization")


@pytest.mark.asyncio
async def test_a_configured_owner_keeps_the_scoped_access_refusal():
    result = await try_execute_slash_command_text(
        _owned_runtime(lambda actor: False),
        _wire(),
        source_channel="workbench_api",
    )

    assert result["ok"] is False
    assert result["error_code"] == "command_menu_forbidden"
    assert result["http_status"] == 403


@pytest.mark.asyncio
async def test_a_configured_and_matching_owner_is_admitted():
    result = await try_execute_slash_command_text(
        _owned_runtime(lambda actor: actor == 7),
        _wire(),
        source_channel="workbench_api",
    )

    assert result["ok"] is True
