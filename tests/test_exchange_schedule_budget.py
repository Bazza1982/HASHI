"""Regression: the schedule route gets its own budget, the accept route keeps 10s.

Root cause of the Shadow-Agent stall: ``/api/bridge/exchange/schedule`` runs
several serialised storage transactions (``ExchangeIngressService.schedule`` ->
``_schedule_key``: inbox read, claim, owner lookup, confirmation bookkeeping),
while ``remote/exchange_transport.py::_post_ingress`` hardcoded a single
``ClientTimeout(total=10)`` for *every* ingress call.  A schedule that ran past
10s was cancelled mid-flight; the cancelled claim rolled the row back to
``accepted`` and the sender saw ``LOCAL_INGRESS_UNAVAILABLE``.
"""

import asyncio
import inspect
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from remote import exchange_transport as module  # noqa: E402
from remote.exchange_transport import ExchangeTransport  # noqa: E402


def test_budgets_are_named_and_ordered():
    assert module.LOCAL_INGRESS_TIMEOUT_SECONDS == 10.0
    assert module.SCHEDULE_INGRESS_TIMEOUT_SECONDS == 30.0
    assert module.SCHEDULE_INGRESS_TIMEOUT_SECONDS > module.LOCAL_INGRESS_TIMEOUT_SECONDS


def test_post_ingress_uses_the_caller_budget_not_a_hardcoded_ten_seconds():
    source = inspect.getsource(ExchangeTransport._post_ingress)
    assert "ClientTimeout(total=timeout_total)" in source
    assert "ClientTimeout(total=10)" not in source
    assert "timeout_total: float = LOCAL_INGRESS_TIMEOUT_SECONDS" in source


def test_the_schedule_call_site_asks_for_the_longer_budget():
    source = inspect.getsource(ExchangeTransport)
    schedule = source.split('"/api/bridge/exchange/schedule"', 1)[1][:200]
    assert "timeout_total=SCHEDULE_INGRESS_TIMEOUT_SECONDS" in schedule
    accept = source.split('"/api/bridge/exchange/accept"', 1)[1][:200]
    assert "timeout_total" not in accept


class _FakeSession:
    seen = []

    def __init__(self, *, timeout=None):
        _FakeSession.seen.append(timeout)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, url, json=None):
        raise RuntimeError("stop after recording the budget")


def _transport():
    transport = object.__new__(ExchangeTransport)
    transport.workbench_port = 8779
    return transport


def _capture(monkeypatch):
    _FakeSession.seen = []
    monkeypatch.setattr(module.aiohttp, "ClientSession", _FakeSession)
    monkeypatch.setattr(module, "local_http_hosts", lambda: ["127.0.0.1"])
    monkeypatch.setattr(
        module, "local_http_url", lambda port, path, host=None: "http://%s:%s%s" % (host, port, path)
    )
    return _FakeSession.seen


def test_default_call_keeps_the_ten_second_window(monkeypatch):
    seen = _capture(monkeypatch)
    with pytest.raises(Exception):
        asyncio.run(
            _transport()._post_ingress("/api/bridge/exchange/accept", prompt="p", evidence={})
        )
    assert [t.total for t in seen] == [10.0]


def test_schedule_budget_reaches_the_real_client(monkeypatch):
    seen = _capture(monkeypatch)
    with pytest.raises(Exception):
        asyncio.run(
            _transport()._post_ingress(
                "/api/bridge/exchange/schedule",
                prompt="p",
                evidence={},
                timeout_total=module.SCHEDULE_INGRESS_TIMEOUT_SECONDS,
            )
        )
    assert [t.total for t in seen] == [30.0]