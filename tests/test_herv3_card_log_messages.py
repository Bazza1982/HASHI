"""Operator-facing HERv3 routing-card log messages.

A routing-card failure must name the runtime operators actually run (HERv3),
while the wire/persistence compatibility identifiers stay on ``herv2``:
``source="herv2-card"``, ``purpose="herv2-card"``, ``_send_herv2_card``,
``format_herv2_card`` and the ``her_v2`` stream metadata key.
"""

from __future__ import annotations

import ast
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator import flexible_agent_runtime as far

MODULE_PATH = Path(far.__file__)


class _Item:
    def __init__(self, request_id: str = "req-1") -> None:
        self.request_id = request_id
        self.silent = False
        self.owner_id = 4242
        self.chat_id = 99
        self.session_surface = "telegram"
        self.channel_key = "chat:99"
        self.session_id = "sess-1"


def _runtime(logger: logging.Logger) -> SimpleNamespace:
    """Minimal stand-in: only what the routing-card path touches on ``self``."""
    return SimpleNamespace(
        logger=logger,
        _should_buffer_during_transfer=lambda request_id: False,
    )


def _response() -> SimpleNamespace:
    return SimpleNamespace(stream_metadata={"her_v2": {"status": "ok"}})


def _prepare(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        far.runtime_pipeline,
        "request_meta_for",
        lambda runtime, request_id: {
            "herv2_at_start": True,
            "ui_locale_at_start": "en",
        },
    )
    monkeypatch.setattr(
        far.ui_language,
        "preferred_locale",
        lambda runtime, actor_id=None: "en",
    )


def _messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records]


def _assert_herv3_only(caplog: pytest.LogCaptureFixture, expected: str) -> None:
    messages = _messages(caplog)
    assert expected in messages, messages
    leaked = [m for m in messages if "herv2" in m.lower()]
    assert not leaked, f"operator-facing log leaked the old name: {leaked}"


@pytest.mark.asyncio
async def test_formatting_failure_names_herv3(monkeypatch, caplog):
    _prepare(monkeypatch)
    import tools.herv2_card as herv2_card

    def boom(*args, **kwargs):
        raise RuntimeError("formatter exploded")

    monkeypatch.setattr(herv2_card, "format_herv2_card", boom)
    monkeypatch.setattr(
        herv2_card, "herv2_card_data_from_metadata", lambda *a, **k: {}
    )

    caplog.set_level(logging.DEBUG)
    await far.FlexibleAgentRuntime._send_herv2_card(
        _runtime(logging.getLogger("test.herv3.format")),
        _Item(),
        response=_response(),
    )

    _assert_herv3_only(caplog, "HERv3 routing card formatting failed")


@pytest.mark.asyncio
async def test_persistence_failure_names_herv3(monkeypatch, caplog):
    _prepare(monkeypatch)
    import tools.herv2_card as herv2_card

    monkeypatch.setattr(
        herv2_card, "format_herv2_card", lambda *a, **k: "card"
    )
    monkeypatch.setattr(
        herv2_card, "herv2_card_data_from_metadata", lambda *a, **k: {}
    )

    def boom(*args, **kwargs):
        raise RuntimeError("session store down")

    monkeypatch.setattr(far.runtime_session, "record_frontend_message", boom)

    caplog.set_level(logging.DEBUG)
    await far.FlexibleAgentRuntime._send_herv2_card(
        _runtime(logging.getLogger("test.herv3.persist")),
        _Item(),
        response=_response(),
    )

    _assert_herv3_only(
        caplog, "HERv3 routing card canonical event persistence failed"
    )


@pytest.mark.asyncio
async def test_uncommitted_card_names_herv3(monkeypatch, caplog):
    _prepare(monkeypatch)
    import tools.herv2_card as herv2_card

    monkeypatch.setattr(
        herv2_card, "format_herv2_card", lambda *a, **k: "card"
    )
    monkeypatch.setattr(
        herv2_card, "herv2_card_data_from_metadata", lambda *a, **k: {}
    )
    monkeypatch.setattr(
        far.runtime_session, "record_frontend_message", lambda *a, **k: None
    )

    caplog.set_level(logging.DEBUG)
    await far.FlexibleAgentRuntime._send_herv2_card(
        _runtime(logging.getLogger("test.herv3.uncommitted")),
        _Item(),
        response=_response(),
    )

    _assert_herv3_only(
        caplog, "HERv3 routing card was not committed to the Session"
    )


@pytest.mark.asyncio
async def test_connector_failure_names_herv3(monkeypatch, caplog):
    _prepare(monkeypatch)
    import tools.herv2_card as herv2_card

    monkeypatch.setattr(
        herv2_card, "format_herv2_card", lambda *a, **k: "card"
    )
    monkeypatch.setattr(
        herv2_card, "herv2_card_data_from_metadata", lambda *a, **k: {}
    )
    monkeypatch.setattr(
        far.runtime_session,
        "record_frontend_message",
        lambda *a, **k: {"session_id": "sess-1", "message_id": "msg-1"},
    )

    # The stub runtime owns no connector: the delivery step raises and the
    # helper must report it under the HERv3 name.
    caplog.set_level(logging.DEBUG)
    await far.FlexibleAgentRuntime._send_herv2_card(
        _runtime(logging.getLogger("test.herv3.connector")),
        _Item(),
        response=_response(),
    )

    _assert_herv3_only(caplog, "HERv3 card connector delivery failed")


def _log_message_literals() -> list[str]:
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr not in {
            "exception",
            "warning",
            "error",
            "critical",
        }:
            continue
        owner = func.value
        if not (isinstance(owner, ast.Attribute) and owner.attr == "logger"):
            continue
        if node.args and isinstance(node.args[0], ast.Constant):
            value = node.args[0].value
            if isinstance(value, str):
                found.append(value)
    return found


def test_no_operator_log_mentions_the_old_name():
    literals = _log_message_literals()
    assert literals, "no logger calls were found - the AST filter is broken"

    leaked = [text for text in literals if "herv2" in text.lower()]
    assert not leaked, f"operator-facing log messages still say herv2: {leaked}"

    for expected in (
        "HERv3 routing card formatting failed",
        "HERv3 routing card canonical event persistence failed",
        "HERv3 routing card was not committed to the Session",
        "HERv3 card connector delivery failed",
    ):
        assert expected in literals, expected


def test_compatibility_identifiers_are_preserved():
    source = MODULE_PATH.read_text(encoding="utf-8")

    # Persistence/wire identifiers stay on herv2 so existing Sessions and
    # projections keep resolving.
    assert 'source="herv2-card"' in source
    assert 'purpose="herv2-card"' in source
    assert 'stream_metadata.get("her_v2")' in source
    assert "def _send_herv2_card(" in source
    assert "from tools.herv2_card import format_herv2_card" in source
