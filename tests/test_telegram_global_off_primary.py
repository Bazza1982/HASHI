"""Instance-wide Telegram switch covers borrowed Telegram primaries.

An internal HChat receipt carries the Agent's durable primary Telegram chat id
as a display handle.  That must not turn the answer into an unconditional
Telegram delivery: after ``/telegram off global`` only a reply to a message the
user really sent from Telegram may still reach Telegram.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from orchestrator.connector_delivery_preferences import set_instance_preference
from orchestrator.frontend_delivery import (
    RUN_DELIVERY_ROUTE_METADATA_KEY,
    RUN_DELIVERY_ROUTE_TYPE,
    RUN_DELIVERY_ROUTE_VERSION,
    freeze_run_delivery_route,
    project_run_delivery_route,
    route_destination,
    run_origin_is_telegram_ingress,
    telegram_delivery_for_admission,
    telegram_mirror_allowed_for_run,
)
from orchestrator.message_context import resolve_message_source_fact
from orchestrator.runtime_session import _surface_and_channel


def _write_instance(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    config_path = root / "agents.json"
    config_path.write_text(
        """
{
  "global": {"authorized_id": 7430217666},
  "agents": [
    {
      "name": "yuhuan",
      "workspace_dir": "workspaces/yuhuan",
      "type": "flex",
      "telegram_mirror_policy": "always_on",
      "is_active": true
    }
  ]
}
""",
        encoding="utf-8",
    )
    return config_path


def _runtime(root: Path, config_path: Path, runs: dict[str, dict] | None = None) -> NS:
    class _Logger:
        def info(self, *_args, **_kwargs):
            pass

        def warning(self, *_args, **_kwargs):
            pass

    runtime = NS(
        name="yuhuan",
        global_config=NS(
            authorized_id=7430217666,
            bridge_home=root,
            config_path=str(config_path),
            instance_id="TELEGRAM_OFF_TEST",
        ),
        logger=_Logger(),
    )
    runtime._request_meta_by_id = runs or {}
    return runtime


def _switch(root: Path, enabled: bool) -> None:
    set_instance_preference(root, "telegram", "mirror", enabled)


def _admission_inputs(
    runtime: NS, *, source: str, chat_id: int, metadata: dict | None = None
) -> dict:
    """Build the admission metadata exactly as the runtime does."""

    base = dict(metadata or {})
    surface, channel, _default_only = _surface_and_channel(
        runtime, source=source, chat_id=chat_id, metadata=base
    )
    return {
        **base,
        "owner_id": "user:7430217666",
        "session_surface": surface,
        "session_channel_key": channel,
    }


def test_internal_hchat_receipt_does_not_claim_a_telegram_session(tmp_path):
    config_path = _write_instance(tmp_path)
    runtime = _runtime(tmp_path, config_path)

    for source in ("hchat-reply:lily", "protocol:message", "protocol:reply"):
        surface, channel, default_only = _surface_and_channel(
            runtime, source=source, chat_id=7430217666, metadata={}
        )
        assert (surface, channel, default_only) == ("workbench", "default", False), source

    # A real Telegram message keeps its Telegram Session, and a Telegram
    # command label still resolves there because it carries a real chat.
    assert _surface_and_channel(
        runtime, source="text", chat_id=7430217666, metadata={}
    )[0] == "telegram"


def test_internal_hchat_receipt_creates_no_telegram_destination_while_off(tmp_path):
    config_path = _write_instance(tmp_path)
    runtime = _runtime(tmp_path, config_path)
    _switch(tmp_path, False)

    metadata = _admission_inputs(runtime, source="hchat-reply:lily", chat_id=7430217666)
    telegram_requested = telegram_delivery_for_admission(
        source="hchat-reply:lily",
        request_metadata=metadata,
        state_root=tmp_path,
        agent_id="yuhuan",
        agent_config_path=config_path,
    )
    assert telegram_requested is False

    route = freeze_run_delivery_route(
        message_source_id=str(
            resolve_message_source_fact(
                source="hchat-reply:lily", chat_id=7430217666, metadata=metadata
            )["id"]
        ),
        session_surface=str(metadata["session_surface"]),
        session_channel_key=str(metadata["session_channel_key"]),
        chat_id=7430217666,
        telegram_requested=telegram_requested,
        terminal_exchange=True,
    )
    assert route_destination(route, "telegram") is None
    assert project_run_delivery_route(route) == {
        "surface": "workbench",
        "mirrors": [],
        "automatic": True,
        "telegram_mirror": False,
    }


def test_re_enabling_the_switch_restores_a_mirror_not_a_primary(tmp_path):
    config_path = _write_instance(tmp_path)
    runtime = _runtime(tmp_path, config_path)
    _switch(tmp_path, True)

    metadata = _admission_inputs(runtime, source="hchat-reply:lily", chat_id=7430217666)
    telegram_requested = telegram_delivery_for_admission(
        source="hchat-reply:lily",
        request_metadata=metadata,
        state_root=tmp_path,
        agent_id="yuhuan",
        agent_config_path=config_path,
    )
    assert telegram_requested is True

    route = freeze_run_delivery_route(
        message_source_id="hchat",
        session_surface=str(metadata["session_surface"]),
        session_channel_key=str(metadata["session_channel_key"]),
        chat_id=7430217666,
        telegram_requested=telegram_requested,
        terminal_exchange=True,
    )
    assert project_run_delivery_route(route) == {
        "surface": "workbench",
        "mirrors": ["telegram"],
        "automatic": True,
        "telegram_mirror": True,
    }


def test_queued_telegram_primary_is_blocked_once_the_switch_is_off(tmp_path):
    config_path = _write_instance(tmp_path)
    route = {
        "type": RUN_DELIVERY_ROUTE_TYPE,
        "version": RUN_DELIVERY_ROUTE_VERSION,
        "scope": "run",
        "primary": {"surface": "telegram", "channel_key": "7430217666"},
        "mirrors": [],
        "automatic": True,
    }
    runtime = _runtime(
        tmp_path,
        config_path,
        runs={
            "req-hchat": {
                "owner_id": "user:7430217666",
                "source": "hchat-reply:lily",
                "request_metadata": {RUN_DELIVERY_ROUTE_METADATA_KEY: route},
            }
        },
    )
    assert telegram_mirror_allowed_for_run(runtime, "req-hchat") is True

    _switch(tmp_path, False)
    # The Run was admitted while Telegram was on. The not-yet-sent task is
    # stopped on its next attempt with the mirror-disabled receipt.
    assert telegram_mirror_allowed_for_run(runtime, "req-hchat") is False

    _switch(tmp_path, True)
    assert telegram_mirror_allowed_for_run(runtime, "req-hchat") is True


def test_real_telegram_inbound_reply_survives_the_switch(tmp_path):
    config_path = _write_instance(tmp_path)
    runtime = _runtime(tmp_path, config_path)
    _switch(tmp_path, False)

    metadata = _admission_inputs(runtime, source="text", chat_id=7430217666)
    assert metadata["session_surface"] == "telegram"
    telegram_requested = telegram_delivery_for_admission(
        source="text",
        request_metadata=metadata,
        state_root=tmp_path,
        agent_id="yuhuan",
        agent_config_path=config_path,
    )
    assert telegram_requested is True

    route = freeze_run_delivery_route(
        message_source_id="telegram",
        session_surface=str(metadata["session_surface"]),
        session_channel_key=str(metadata["session_channel_key"]),
        chat_id=7430217666,
        telegram_requested=telegram_requested,
    )
    assert route_destination(route, "telegram") is not None
    assert project_run_delivery_route(route)["surface"] == "telegram"

    runtime._request_meta_by_id = {
        "req-inbound": {
            "owner_id": "user:7430217666",
            "source": "text",
            "request_metadata": {RUN_DELIVERY_ROUTE_METADATA_KEY: route},
        }
    }
    assert telegram_mirror_allowed_for_run(runtime, "req-inbound") is True


def test_message_context_snapshot_proves_real_telegram_ingress(tmp_path):
    config_path = _write_instance(tmp_path)
    route = {
        "type": RUN_DELIVERY_ROUTE_TYPE,
        "version": RUN_DELIVERY_ROUTE_VERSION,
        "scope": "run",
        "primary": {"surface": "telegram", "channel_key": "7430217666"},
        "mirrors": [],
        "automatic": True,
    }
    inbound = {
        "message_source": {"id": "telegram"},
        "legacy_source": "text",
    }
    internal = {
        "message_source": {"id": "hchat"},
        "legacy_source": "hchat-reply:lily",
    }
    runtime = _runtime(
        tmp_path,
        config_path,
        runs={
            "req-snap-in": {
                "owner_id": "user:7430217666",
                "request_metadata": {
                    RUN_DELIVERY_ROUTE_METADATA_KEY: route,
                    "message_context_snapshot": inbound,
                },
            },
            "req-snap-out": {
                "owner_id": "user:7430217666",
                "request_metadata": {
                    RUN_DELIVERY_ROUTE_METADATA_KEY: route,
                    "message_context_snapshot": internal,
                },
            },
        },
    )
    _switch(tmp_path, False)

    in_run = runtime._request_meta_by_id["req-snap-in"]
    out_run = runtime._request_meta_by_id["req-snap-out"]
    assert run_origin_is_telegram_ingress(
        in_run, in_run["request_metadata"]
    ) is True
    assert run_origin_is_telegram_ingress(
        out_run, out_run["request_metadata"]
    ) is False
    assert telegram_mirror_allowed_for_run(runtime, "req-snap-in") is True
    assert telegram_mirror_allowed_for_run(runtime, "req-snap-out") is False


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("text", True),
        ("telegram", True),
        ("photo", True),
        ("hchat-reply:lily", False),
        ("protocol:reply", False),
        ("scheduler", False),
        ("bridge:hchat", False),
        ("skill:wiki", None),
    ],
)
def test_source_classification_never_guesses(source, expected):
    from orchestrator.frontend_delivery import source_is_telegram_ingress

    assert source_is_telegram_ingress(source) is expected
# HASHI-Fingerprint: hfp_fc3c34cf52e2479aa5b415dff34d810c
