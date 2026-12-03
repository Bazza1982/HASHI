"""SCM entrypoint contract for the installed Hashi Remote service.

The installer registers ``remote/service.py`` with the Service Control Manager.
These tests cover the pieces that do not need a real service database: argument
transport, the ready/stop handshake and the failure a silent exit must report.
"""
from __future__ import annotations

import asyncio
import base64
import json
import threading

import pytest

from remote import service
from remote.main import HashiRemoteApplication


def _encoded(arguments: list[str]) -> str:
    return base64.b64encode(json.dumps(arguments).encode("utf-8")).decode("ascii")


def test_service_entrypoint_requires_an_installed_name_and_home():
    with pytest.raises(SystemExit):
        service.parse_args([])
    with pytest.raises(SystemExit):
        service.parse_args(["--service-name", "HashiRemote-test"])
    arguments = service.parse_args(
        ["--service-name", "HashiRemote-test", "--hashi-root", r"C:\hashi-test"]
    )
    assert arguments.service_name == "HashiRemote-test"
    assert arguments.remote_args_base64 == ""


def test_remote_arguments_round_trip_as_json():
    arguments = ["--supervised", "--hashi-root", r"C:\hashi test\测试", "--log-file", "a b.log"]
    assert service.decode_remote_arguments(_encoded(arguments)) == arguments
    assert service.decode_remote_arguments("") == []


@pytest.mark.parametrize(
    "payload",
    [
        base64.b64encode(b"not json").decode("ascii"),
        base64.b64encode(b'{"a": 1}').decode("ascii"),
        base64.b64encode(b'[1, 2]').decode("ascii"),
        "@@@not-base64@@@",
    ],
)
def test_remote_arguments_reject_malformed_payloads(payload):
    # A malformed payload must stop the service at start instead of running
    # Remote with invented arguments.
    with pytest.raises(SystemExit):
        service.decode_remote_arguments(payload)


@pytest.mark.asyncio
async def test_serve_reports_ready_and_stops_the_application(monkeypatch):
    seen: dict[str, object] = {}
    exited = threading.Event()

    def fake_remote(arguments, *, stop_event=None):
        seen["arguments"] = arguments
        seen["stop_event"] = stop_event
        # A real Remote keeps running until the service host asks it to stop.
        assert stop_event is not None
        while not stop_event.wait(0.01):
            pass
        exited.set()
        return 0

    monkeypatch.setattr(service, "remote_main", fake_remote)
    ready = threading.Event()
    stopped = asyncio.Event()

    async def drive():
        serve = service.build_serve(["--hashi-root", r"C:\hashi-test", "--supervised"])
        task = asyncio.ensure_future(
            serve(r"C:\hashi-test", stopped=stopped, on_ready=ready.set)
        )
        await asyncio.sleep(0.05)
        assert ready.is_set()
        stopped.set()
        await task

    await asyncio.wait_for(drive(), timeout=10)
    assert exited.is_set()
    assert seen["stop_event"].is_set()
    assert seen["arguments"] == ["--hashi-root", r"C:\hashi-test", "--supervised"]


@pytest.mark.asyncio
async def test_serve_reports_an_unrequested_exit(monkeypatch):
    monkeypatch.setattr(service, "remote_main", lambda arguments, *, stop_event=None: 7)
    stopped = asyncio.Event()

    async def drive():
        serve = service.build_serve(["--hashi-root", r"C:\hashi-test"])
        await serve(r"C:\hashi-test", stopped=stopped, on_ready=lambda: None)

    # SCM must see a failure, and the message must carry Remote's own status.
    with pytest.raises(RuntimeError, match="status 7"):
        await asyncio.wait_for(drive(), timeout=10)


def test_application_run_follows_an_external_stop_without_signal_handlers(
    tmp_path, monkeypatch,
):
    application = HashiRemoteApplication(hashi_root=tmp_path, use_tls=False)
    handlers: list[tuple] = []

    monkeypatch.setattr(application, "_setup_logging", lambda: None)
    monkeypatch.setattr(
        HashiRemoteApplication, "_setup_signals", lambda self: handlers.append(("signals",))
    )
    monkeypatch.setattr(application, "shutdown", lambda: application._shutdown_event.set())

    async def run_forever():
        while not application._shutdown_event.is_set():
            await asyncio.sleep(0.01)

    monkeypatch.setattr(application, "_run_async", run_forever)

    stop_event = threading.Event()
    timer = threading.Timer(0.1, stop_event.set)
    timer.start()
    try:
        # A service starts on an SCM callback thread, where signal handlers are
        # unavailable, so run() must honour the shared stop event instead.
        assert application.run(stop_event=stop_event) == 0
    finally:
        timer.cancel()
    assert handlers == []
    assert application._shutdown_event.is_set()
