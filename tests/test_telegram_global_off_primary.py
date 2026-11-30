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


class _HalServer:
    def __init__(self, runtime):
        self._map = {"yuhuan": runtime}

    def _runtime_map(self):
        return self._map


class _HalRuntime:
    """The minimum a HAL dispatch needs from an Agent runtime."""

    name = "yuhuan"
    telegram_connected = True

    def __init__(self):
        self.calls = []

    async def enqueue_api_text(self, text, **kwargs):
        self.calls.append({"text": text, **kwargs})
        return "req-hal"


def _hal_dispatch(monkeypatch, chat_id=7430217666):
    """Run the real HAL dispatch entry and return what it admitted."""

    import asyncio

    from hal.dispatch import GatewayDispatchAdapter
    from orchestrator import runtime_session

    monkeypatch.setattr(
        runtime_session, "primary_telegram_chat_id", lambda _runtime: chat_id
    )
    runtime = _HalRuntime()
    adapter = GatewayDispatchAdapter(_HalServer(runtime))
    asyncio.run(
        adapter.dispatch_prompt(
            target_agent="yuhuan",
            text="do the thing",
            idempotency_key="hal:exec:0",
            exec_id="exec-1",
            stage=0,
        )
    )
    assert len(runtime.calls) == 1
    return runtime.calls[0]


def test_hal_dispatch_keeps_an_internal_source_not_a_telegram_ingress(
    tmp_path, monkeypatch
):
    config_path = _write_instance(tmp_path)
    runtime = _runtime(tmp_path, config_path)
    call = _hal_dispatch(monkeypatch)
    assert call["source"] == "hal"
    assert call["deliver_to_telegram"] is True

    metadata = _admission_inputs(
        runtime,
        source=str(call["source"]),
        chat_id=call["chat_id"],
        metadata=dict(call["request_metadata"]),
    )
    # HAL keeps its Telegram conversation Session, but the borrowed chat id is
    # a notification target, never proof of Telegram ingress.
    assert metadata["session_surface"] == "telegram"

    fact = resolve_message_source_fact(
        source=str(call["source"]), chat_id=call["chat_id"], metadata=metadata
    )
    assert fact["id"] == "hashi.internal"

    _switch(tmp_path, False)
    telegram_requested = telegram_delivery_for_admission(
        source=str(call["source"]),
        request_metadata=metadata,
        state_root=tmp_path,
        agent_id="yuhuan",
        agent_config_path=config_path,
    )
    assert telegram_requested is False
    route = freeze_run_delivery_route(
        message_source_id=str(fact["id"]),
        session_surface=str(metadata["session_surface"]),
        session_channel_key=str(metadata["session_channel_key"]),
        chat_id=call["chat_id"],
        telegram_requested=telegram_requested,
    )
    assert route_destination(route, "telegram") is None

    # Switched back on, HAL keeps its notification but never claims the Run
    # arrived from Telegram, so the send-time switch still governs it.
    _switch(tmp_path, True)
    telegram_requested = telegram_delivery_for_admission(
        source=str(call["source"]),
        request_metadata=metadata,
        state_root=tmp_path,
        agent_id="yuhuan",
        agent_config_path=config_path,
    )
    assert telegram_requested is True
    route = freeze_run_delivery_route(
        message_source_id=str(fact["id"]),
        session_surface=str(metadata["session_surface"]),
        session_channel_key=str(metadata["session_channel_key"]),
        chat_id=call["chat_id"],
        telegram_requested=telegram_requested,
    )
    assert route_destination(route, "telegram") is not None
    run = {
        "owner_id": "user:7430217666",
        "source": "hal",
        "request_metadata": {
            RUN_DELIVERY_ROUTE_METADATA_KEY: route,
            "message_context_snapshot": {"message_source": fact},
        },
    }
    assert run_origin_is_telegram_ingress(run, run["request_metadata"]) is False

    # Admission allowed it, so the send-time check must be the one that stops
    # the notification once the switch goes off.
    runtime._request_meta_by_id = {"req-hal-on": run}
    assert telegram_mirror_allowed_for_run(runtime, "req-hal-on") is True
    _switch(tmp_path, False)
    assert telegram_mirror_allowed_for_run(runtime, "req-hal-on") is False
    _switch(tmp_path, True)

    # A HAL target without a Telegram binding keeps the non-Telegram path.
    call = _hal_dispatch(monkeypatch, chat_id=None)
    assert call["chat_id"] == 0
    assert call["deliver_to_telegram"] is False
    metadata = _admission_inputs(
        runtime, source=str(call["source"]), chat_id=call["chat_id"]
    )
    fact = resolve_message_source_fact(
        source=str(call["source"]), chat_id=call["chat_id"], metadata=metadata
    )
    route = freeze_run_delivery_route(
        message_source_id=str(fact["id"]),
        session_surface=str(metadata["session_surface"]),
        session_channel_key=str(metadata["session_channel_key"]),
        chat_id=call["chat_id"],
        telegram_requested=telegram_delivery_for_admission(
            source=str(call["source"]),
            request_metadata=metadata,
            state_root=tmp_path,
            agent_id="yuhuan",
            agent_config_path=config_path,
        ),
    )
    assert route_destination(route, "telegram") is None


def _persisted_primary_run(
    root: Path,
    *,
    request_id: str,
    source: str,
    snapshot: dict,
):
    """Save one Run exactly as admission would, then reopen the database."""

    from orchestrator.session_store import SessionStore

    store = SessionStore(
        root / "state" / "sessions.sqlite3", instance_id="TELEGRAM_OFF_TEST"
    )
    owner = "user:7430217666"
    session = store.create_session(owner_id=owner, agent_id="yuhuan", is_default=True)
    route = {
        "type": RUN_DELIVERY_ROUTE_TYPE,
        "version": RUN_DELIVERY_ROUTE_VERSION,
        "scope": "run",
        "primary": {"surface": "telegram", "channel_key": "7430217666"},
        "mirrors": [],
        "automatic": True,
    }
    store.accept_run(
        session_id=session["session_id"],
        owner_id=owner,
        agent_id="yuhuan",
        request_id=request_id,
        text="queued answer",
        source=source,
        idempotency_key=request_id,
        message_context=snapshot,
        delivery_route=route,
    )
    # Reopening drops every in-memory trace of the admission, exactly like a
    # Worker restart before the queued answer was sent.
    return SessionStore(
        root / "state" / "sessions.sqlite3", instance_id="TELEGRAM_OFF_TEST"
    )


def test_recovered_internal_primary_obeys_the_switch_after_a_restart(tmp_path):
    config_path = _write_instance(tmp_path)
    store = _persisted_primary_run(
        tmp_path,
        request_id="req-recovered-hchat",
        source="hchat-reply:lily",
        snapshot={
            "message_source": {"id": "hchat"},
            "legacy_source": "hchat-reply:lily",
        },
    )
    runtime = NS(
        name="yuhuan",
        session_store=store,
        global_config=NS(
            authorized_id=7430217666,
            bridge_home=tmp_path,
            config_path=str(config_path),
            instance_id="TELEGRAM_OFF_TEST",
        ),
        logger=NS(info=lambda *a, **k: None, warning=lambda *a, **k: None),
    )
    runtime._request_meta_by_id = {}

    _switch(tmp_path, True)
    assert (
        telegram_mirror_allowed_for_run(
            runtime, "req-recovered-hchat", owner_id="user:7430217666"
        )
        is True
    )

    _switch(tmp_path, False)
    assert (
        telegram_mirror_allowed_for_run(
            runtime, "req-recovered-hchat", owner_id="user:7430217666"
        )
        is False
    )


def test_recovered_real_telegram_inbound_keeps_its_reply(tmp_path):
    config_path = _write_instance(tmp_path)
    store = _persisted_primary_run(
        tmp_path,
        request_id="req-recovered-inbound",
        source="text",
        snapshot={
            "message_source": {"id": "telegram"},
            "legacy_source": "text",
        },
    )
    runtime = NS(
        name="yuhuan",
        session_store=store,
        global_config=NS(
            authorized_id=7430217666,
            bridge_home=tmp_path,
            config_path=str(config_path),
            instance_id="TELEGRAM_OFF_TEST",
        ),
        logger=NS(info=lambda *a, **k: None, warning=lambda *a, **k: None),
    )
    runtime._request_meta_by_id = {}

    _switch(tmp_path, False)
    assert (
        telegram_mirror_allowed_for_run(
            runtime, "req-recovered-inbound", owner_id="user:7430217666"
        )
        is True
    )
def test_explicit_internal_source_outranks_an_inferred_telegram_snapshot():
    """A snapshot's Telegram label never overrules the Run's own source."""

    legacy_hal = {
        "message_context_snapshot": {
            "message_source": {"id": "telegram"},
            "legacy_source": "hal",
        }
    }
    assert run_origin_is_telegram_ingress({"source": "hal"}, legacy_hal) is False

    real_inbound = {
        "message_context_snapshot": {
            "message_source": {"id": "telegram"},
            "legacy_source": "text",
        }
    }
    assert run_origin_is_telegram_ingress({"source": "text"}, real_inbound) is True

    # An unrecognised source stays with the snapshot: no guess in either
    # direction, which keeps historical behaviour for anything not classified.
    unknown = {"message_context_snapshot": {"message_source": {"id": "telegram"}}}
    assert run_origin_is_telegram_ingress({"source": "manual"}, unknown) is True


def test_recovered_legacy_hal_primary_obeys_the_switch_after_a_restart(tmp_path):
    """An older build saved a borrowed chat id as ``message_source`` telegram.

    The Run's own source still reads ``hal``, so the recovered task must obey
    the instance switch rather than answer as a real Telegram conversation.
    """

    config_path = _write_instance(tmp_path)
    store = _persisted_primary_run(
        tmp_path,
        request_id="req-recovered-legacy-hal",
        source="hal",
        snapshot={
            "message_source": {"id": "telegram"},
            "legacy_source": "hal",
        },
    )
    runtime = _runtime(tmp_path, config_path)
    runtime.session_store = store

    _switch(tmp_path, False)
    assert (
        telegram_mirror_allowed_for_run(
            runtime, "req-recovered-legacy-hal", owner_id="user:7430217666"
        )
        is False
    )

    _switch(tmp_path, True)
    assert (
        telegram_mirror_allowed_for_run(
            runtime, "req-recovered-legacy-hal", owner_id="user:7430217666"
        )
        is True
    )


# HASHI-Fingerprint: hfp_fc3c34cf52e2479aa5b415dff34d810c
