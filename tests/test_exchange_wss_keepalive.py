"""WSS keepalive and reconnect-grace contract for the Exchange transport."""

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


def _transport(ws):
    transport = ExchangeTransport.__new__(ExchangeTransport)
    transport._ws = ws
    transport._ready_event = asyncio.Event()
    transport._ready_event.set()
    transport._config = SimpleNamespace(enabled=True)
    return transport


@pytest.mark.asyncio
async def test_a_live_socket_is_used_without_waiting():
    ws = _Ws()
    transport = _transport(ws)
    awaited = []

    async def fake_wait(timeout: float = 10) -> None:
        awaited.append(timeout)

    transport._wait_ready = fake_wait
    assert await transport._ws_for_send() is ws
    assert awaited == []


@pytest.mark.asyncio
async def test_a_socket_closed_by_1006_is_waited_out_instead_of_failing():
    transport = _transport(_Ws(closed=True))
    awaited = []

    async def fake_wait(timeout: float = 10) -> None:
        awaited.append(timeout)
        transport._ws = _Ws()  # the reconnect loop finished during the grace

    transport._wait_ready = fake_wait
    ws = await transport._ws_for_send()
    assert ws is not None and not ws.closed
    assert awaited == [RECONNECT_GRACE_SECONDS]
    assert 0 < RECONNECT_GRACE_SECONDS < 10


@pytest.mark.asyncio
async def test_a_reconnect_that_never_lands_still_reports_unavailable():
    transport = _transport(None)

    async def failing_wait(timeout: float = 10) -> None:
        raise ExchangeTransportError("EXCHANGE_UNAVAILABLE", retryable=True)

    transport._wait_ready = failing_wait
    assert await transport._ws_for_send() is None


def test_the_upgrade_negotiates_a_heartbeat_inside_the_idle_window():
    source = SOURCE.read_text(encoding="utf-8")
    assert "heartbeat=WSS_HEARTBEAT_SECONDS" in source
    assert 0 < WSS_HEARTBEAT_SECONDS <= 60