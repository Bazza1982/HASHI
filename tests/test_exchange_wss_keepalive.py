"""WSS keepalive and reconnect-readiness contract for the Exchange transport.

The transport's send gate must hand out a socket only once *that* socket has
finished hello/welcome/publish; an open socket is visible long before its
sender publish is confirmed, and a 1006 close leaves the old readiness behind
until the disconnect handler runs.  A disabled Exchange must also keep its own
non-retryable answer instead of turning into a retryable outage.
"""

import asyncio
import pathlib
from types import SimpleNamespace

import pytest

from remote.exchange_transport import (
    ExchangeTransport,
    ExchangeTransportError,
    RECONNECT_GRACE_SECONDS,
    WSS_HEARTBEAT_SECONDS,
)

SOURCE = pathlib.Path(__file__).resolve().parents[1] / "remote" / "exchange_transport.py"


class _Ws:
    def __init__(self, closed: bool = False) -> None:
        self.closed = closed


def _transport(ws, published_ws=None, enabled=True):
    transport = ExchangeTransport.__new__(ExchangeTransport)
    transport._ws = ws
    transport._ready_event = asyncio.Event()
    transport._ready_ws = published_ws
    if published_ws is not None:
        transport._ready_event.set()
    transport._config = SimpleNamespace(enabled=enabled)
    return transport


def test_a_socket_that_published_its_handshake_is_used_without_waiting():
    ws = _Ws()
    transport = _transport(ws, published_ws=ws)
    assert asyncio.run(transport._ws_for_send(timeout=0.2)) is ws


def test_an_open_socket_without_its_publish_confirmation_is_waited_for():
    ws = _Ws()  # upgraded, hello sent, welcome/publish still outstanding
    transport = _transport(ws)

    async def scenario():
        async def publish_soon():
            await asyncio.sleep(0.1)
            transport._ready_ws = ws
            transport._ready_event.set()

        publisher = asyncio.create_task(publish_soon())
        try:
            return await transport._ws_for_send(timeout=2.0)
        finally:
            await publisher

    assert asyncio.run(scenario()) is ws


def test_an_unpublished_socket_is_never_handed_out():
    ws = _Ws()  # open socket, publish never confirmed inside the window
    transport = _transport(ws)
    assert asyncio.run(transport._ws_for_send(timeout=0.2)) is None


def test_readiness_of_the_previous_socket_does_not_count():
    stale = _Ws()
    fresh = _Ws()  # reconnected socket, handshake not finished yet
    transport = _transport(fresh, published_ws=stale)
    assert asyncio.run(transport._ws_for_send(timeout=0.2)) is None


def test_a_socket_that_closed_while_published_is_not_reused():
    ws = _Ws(closed=True)
    transport = _transport(ws, published_ws=ws)
    assert asyncio.run(transport._ws_for_send(timeout=0.2)) is None


def test_a_disabled_exchange_keeps_its_own_error():
    transport = _transport(None, enabled=False)
    with pytest.raises(ExchangeTransportError) as caught:
        asyncio.run(transport._ws_for_send(timeout=0.2))
    assert caught.value.code == "EXCHANGE_DISABLED"
    assert caught.value.retryable is False


def test_readiness_is_published_with_the_socket_it_belongs_to():
    source = SOURCE.read_text(encoding="utf-8")
    assert "self._ready_ws = ws\n                self._ready_event.set()" in source
    assert "self._ready_ws = None\n                self._ready_event.clear()" in source


def test_the_upgrade_negotiates_a_heartbeat_inside_the_idle_window():
    source = SOURCE.read_text(encoding="utf-8")
    assert "heartbeat=WSS_HEARTBEAT_SECONDS" in source
    assert 0 < WSS_HEARTBEAT_SECONDS <= 60
    assert RECONNECT_GRACE_SECONDS > 0
