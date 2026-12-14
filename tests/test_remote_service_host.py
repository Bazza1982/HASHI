"""SCM entrypoint contract for the installed Hashi Remote service.

The installer registers ``remote/service.py`` with the Service Control Manager.
These tests cover the pieces that do not need a real service database: argument
transport, the ready/stop handshake, the pre-ready stop that must cancel a
start, and the failure a silent exit must report.
"""
from __future__ import annotations

import asyncio
import base64
import json
import threading

import pytest

import remote.main as main_module
from remote import service
from remote.main import HashiRemoteApplication


def _encoded(arguments: list[str]) -> str:
    return base64.b64encode(json.dumps(arguments).encode("utf-8")).decode("ascii")


def _wait_until(predicate, timeout=5.0) -> None:
    async def _poll():
        deadline = asyncio.get_running_loop().time() + timeout
        while not predicate():
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("condition did not settle in time")
            await asyncio.sleep(0.02)

    return _poll()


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

    def fake_remote(arguments, *, stop_event=None, ready_event=None):
        seen["arguments"] = arguments
        seen["stop_event"] = stop_event
        # A real Remote keeps running until the service host asks it to stop.
        assert stop_event is not None and ready_event is not None
        ready_event.set()  # the listener is up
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
        await _wait_until(ready.is_set)
        stopped.set()
        await task

    await asyncio.wait_for(drive(), timeout=10)
    assert exited.is_set()
    assert seen["stop_event"].is_set()
    assert seen["arguments"] == ["--hashi-root", r"C:\hashi-test", "--supervised"]


@pytest.mark.asyncio
async def test_ready_is_published_only_once_the_application_listens(monkeypatch):
    # An installed service that reports RUNNING while Remote is still loading
    # hides a start that never accepts a peer.
    listening = threading.Event()

    def fake_remote(arguments, *, stop_event=None, ready_event=None):
        assert listening.wait(10)
        ready_event.set()
        while not stop_event.wait(0.01):
            pass
        return 0

    monkeypatch.setattr(service, "remote_main", fake_remote)
    ready = threading.Event()
    stopped = asyncio.Event()

    async def drive():
        serve = service.build_serve(["--hashi-root", r"C:\hashi-test"])
        task = asyncio.ensure_future(
            serve(r"C:\hashi-test", stopped=stopped, on_ready=ready.set)
        )
        await asyncio.sleep(0.3)
        assert not ready.is_set()  # still initialising: SCM stays in START_PENDING
        listening.set()
        await _wait_until(ready.is_set)
        stopped.set()
        await task

    await asyncio.wait_for(drive(), timeout=15)


@pytest.mark.asyncio
async def test_a_stop_before_ready_cancels_the_start(monkeypatch):
    # SCM can send STOP while the application is still reading its instance.
    # The start must be cancelled inside the application instead of publishing
    # a listener for a stop that was already requested.
    arrived = threading.Event()
    seen: dict[str, object] = {}

    def fake_remote(arguments, *, stop_event=None, ready_event=None):
        seen["stop_event"] = stop_event
        arrived.set()
        while not stop_event.wait(0.01):
            pass  # initialising; never reports listening
        return 0

    monkeypatch.setattr(service, "remote_main", fake_remote)
    stopped = asyncio.Event()
    published: list[str] = []

    async def drive():
        serve = service.build_serve(["--hashi-root", r"C:\hashi-test"])
        task = asyncio.ensure_future(
            serve(r"C:\hashi-test", stopped=stopped, on_ready=lambda: published.append("ready"))
        )
        await _wait_until(arrived.is_set)
        stopped.set()
        await task

    await asyncio.wait_for(drive(), timeout=10)
    assert published == []
    assert seen["stop_event"].is_set()


@pytest.mark.asyncio
async def test_initialisation_is_cancelled_before_the_runtime_claim(tmp_path, monkeypatch):
    application = HashiRemoteApplication(hashi_root=tmp_path, use_tls=False)
    claims: list[dict] = []
    monkeypatch.setattr(
        main_module,
        "_load_instance_info",
        lambda *args, **kwargs: {
            "instance_id": "STOPPED-EARLY",
            "workbench_port": 1,
            "platform": "test",
        },
    )
    monkeypatch.setattr(
        main_module, "write_runtime_claim", lambda **kwargs: claims.append(kwargs)
    )
    # The stop lands exactly where the service test pauses: after the instance
    # read, before anything is claimed or bound.
    application._shutdown_event.set()
    await asyncio.wait_for(application._run_async(), timeout=10)
    assert claims == []
    assert application._uvicorn_server is None


@pytest.mark.asyncio
async def test_serve_reports_an_unrequested_exit(monkeypatch):
    def fake_remote(arguments, *, stop_event=None, ready_event=None):
        return 7

    monkeypatch.setattr(service, "remote_main", fake_remote)
    stopped = asyncio.Event()

    async def drive():
        serve = service.build_serve(["--hashi-root", r"C:\hashi-test"])
        await serve(r"C:\hashi-test", stopped=stopped, on_ready=lambda: None)

    # SCM must see a failure, and the message must carry Remote's own status.
    with pytest.raises(RuntimeError, match="status 7"):
        await asyncio.wait_for(drive(), timeout=10)


def test_a_starting_service_still_accepts_a_stop_control():
    # SCM may cancel a start that is not serving yet. Advertising STOP only once
    # RUNNING made that control invalid (error 1052), so startup could not be
    # cancelled at all.
    import ctypes
    from ctypes import wintypes

    from orchestrator.permissions import windows_service as host_module

    class NativeStatus(ctypes.Structure):
        _fields_ = [
            (name, wintypes.DWORD)
            for name in (
                "service_type",
                "state",
                "accepted",
                "win32_exit_code",
                "service_exit_code",
                "checkpoint",
                "wait_hint_ms",
            )
        ]

    class Native:
        def __init__(self):
            self.reported = []

        def SetServiceStatus(self, handle, pointer):
            self.reported.append(pointer._obj)
            return 1

    api = object.__new__(host_module.WindowsServiceAPI)
    api.native = Native()
    api.status_type = NativeStatus
    api.ctypes = ctypes
    api.handle = 1

    api.set_status(host_module.ServiceStatus(host_module.START_PENDING, 1, 30000))
    assert api.native.reported[-1].accepted & 1  # SERVICE_ACCEPT_STOP
    api.set_status(host_module.ServiceStatus(host_module.RUNNING))
    assert api.native.reported[-1].accepted & 1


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

@pytest.mark.asyncio
@pytest.mark.parametrize("stop_at", ["protocol_start", "live_endpoint", "while_serving"])
async def test_a_stop_after_the_runtime_claim_never_leaves_a_live_endpoint(
    tmp_path, monkeypatch, stop_at,
):
    # A STOP can land after the runtime claim exists but before the listener
    # accepts a peer. shutdown() has already run its own cleanup at that point,
    # so a start that keeps going would republish the endpoint after it was
    # removed - and then bind a listener for a stop that was already requested.
    application = HashiRemoteApplication(hashi_root=tmp_path, use_tls=False)
    claims: list[dict] = []
    endpoints: list[str] = []
    withdrawn: list[str] = []
    component_stops: list[str] = []

    class FakeTokenSnapshot:
        state = "valid"
        error = None
        token = None
        revision = "fixture"

        def require_valid(self, _root):
            return None

    class FakeDiscovery:
        backend_name = "test"

        def __init__(self, **_kwargs):
            pass

        async def advertise(self, _peer):
            return False

        async def stop(self):
            component_stops.append("discovery")

        def get_status(self):
            return {
                "backend": "test",
                "readiness": "degraded",
                "advertising": False,
                "browsing": False,
            }

    class FakeProtocolManager:
        def __init__(self, **_kwargs):
            pass

        def record_shared_token_config_state(self, _state, _error):
            return None

        def get_local_agent_directory_state(self):
            return {"version": "fixture", "directory_state": "fresh"}

        def reload_shared_token(self, _token):
            return True

        async def start(self):
            if stop_at == "protocol_start":
                application._shutdown_event.set()

        async def stop(self):
            component_stops.append("protocol")

    monkeypatch.setattr(
        main_module,
        "_load_instance_info",
        lambda *args, **kwargs: {
            "instance_id": "STOPPED-ON-START",
            "display_name": "Stopped On Start",
            "hashi_version": "test",
            "workbench_port": 1,
            "platform": "test",
        },
    )
    monkeypatch.setattr(
        main_module,
        "write_runtime_claim",
        lambda **kwargs: claims.append(kwargs) or {"instance_id": "STOPPED-ON-START"},
    )
    monkeypatch.setattr(
        main_module,
        "remove_runtime_claim",
        lambda root, *, pid: withdrawn.append("claim"),
    )
    monkeypatch.setattr(main_module, "remove_live_endpoint", lambda _root, iid: withdrawn.append(iid))
    monkeypatch.setattr(main_module, "load_shared_token_snapshot", lambda *args, **kwargs: FakeTokenSnapshot())
    class FakeServer:
        started = False

        def __init__(self, _config):
            pass

        async def serve(self):
            self.started = True
            if stop_at == "while_serving":
                # The stop arrives once the listener accepts work, so no start
                # barrier can see it: the exit path itself has to withdraw the
                # endpoint and the claim the start published.
                application._shutdown_event.set()

    monkeypatch.setattr(main_module, "LanDiscovery", FakeDiscovery)
    monkeypatch.setattr(main_module, "ProtocolManager", FakeProtocolManager)
    monkeypatch.setattr(main_module.uvicorn, "Server", FakeServer)

    def publish_endpoint(_root, peer):
        endpoints.append(peer.instance_id)
        if stop_at == "live_endpoint":
            # The stop arrives once the endpoint is on disk, exactly the window
            # between the claim and the listener.
            application._shutdown_event.set()

    monkeypatch.setattr(main_module, "write_live_endpoint", publish_endpoint)

    await asyncio.wait_for(application._run_async(), timeout=30)

    assert claims  # the claim existed before the stop landed
    assert withdrawn == ["claim", "STOPPED-ON-START"] or withdrawn == ["STOPPED-ON-START", "claim"]
    assert component_stops == ["discovery", "protocol"]
    if stop_at == "protocol_start":
        # Nothing was published, and no listener was even built.
        assert endpoints == []
        assert application._uvicorn_server is None
    else:
        assert endpoints == ["STOPPED-ON-START"]  # written, then withdrawn again
        assert application._uvicorn_server is not None
        assert application._uvicorn_server.started is (stop_at == "while_serving")


def test_the_service_entrypoint_can_hand_readiness_to_the_real_remote_main():
    """The SCM host must not report RUNNING before Remote listens.

    ``remote/service.py`` passes ``stop_event`` and ``ready_event`` into
    ``remote.main.main``. Nothing in a stub-remote test notices when the real
    entry point stops accepting that keyword - the service then starts, raises
    ``TypeError`` inside the SCM callback thread, and is reported as a failed
    start with no log line explaining it.
    """

    import inspect

    parameters = inspect.signature(service.remote_main).parameters
    assert "ready_event" in parameters, sorted(parameters)
    assert parameters["ready_event"].kind is inspect.Parameter.KEYWORD_ONLY
    assert parameters["ready_event"].default is None
    assert "stop_event" in parameters


@pytest.mark.parametrize("is_task", [True, False])
def test_windows_remote_task_exits_for_a_new_core(tmp_path, monkeypatch, is_task):
    from concurrent.futures import Future
    from types import SimpleNamespace

    from starlette.datastructures import State

    app = HashiRemoteApplication(hashi_root=tmp_path, supervised=True)
    app._instance_id = "TEST"
    listener = SimpleNamespace(
        should_exit=False, config=SimpleNamespace(timeout_graceful_shutdown=None),
    )
    app._uvicorn_server = listener
    monkeypatch.setattr(main_module, "os", SimpleNamespace(name="nt", getpid=main_module.os.getpid))
    monkeypatch.setattr(main_module, "HASHI_LIVENESS_PROBE_SECONDS", 0)
    monkeypatch.setattr(app, "_setup_logging", lambda: None)
    monkeypatch.setattr(app, "_setup_signals", lambda: None)
    monkeypatch.setattr(app, "_follow_stop_event", lambda event: None)

    def snapshot(pid, instance_id="TEST"):
        return {"hashi_state": "active", "health": {
            "ok": True, "instance_id": instance_id, "kernel_pid": pid,
        }}

    observations = (
        snapshot(101),
        {"hashi_state": "inactive", "health": None},
        snapshot(202, "OTHER"),
        snapshot(None),
        snapshot(101),
        snapshot(202),
        snapshot(202),
    )
    replies = iter(observations)
    observed = []
    restart = Future()
    api_state = State({"restart_tasks": set()})

    def probe(*, timeout):
        item = next(replies, None)
        if item is None:
            app._shutdown_event.set()
            return {"hashi_state": "inactive"}
        assert not listener.should_exit
        observed.append(item)
        if len(observed) == len(observations) - 1:
            api_state.restart_tasks.add(restart)
        elif len(observed) == len(observations):
            restart.set_result(None)
        return item

    async def maintain(**kwargs):
        pass

    async def run():
        app._observe_local_core(probe(timeout=0.8))
        await app._continuous_advertisement_loop(
            api_state=api_state, instance_info={}, instance_id="TEST", workbench_port=42, local_capabilities=[],
        )

    monkeypatch.setattr(main_module, "refresh_hashi_liveness", probe)
    monkeypatch.setattr(app, "_maintain_discovery_once", maintain)
    monkeypatch.setattr(app, "_run_async", run)
    result = app.run(stop_event=None if is_task else threading.Event())
    assert observed == list(observations)
    assert result == (75 if is_task else 0)
    assert listener.should_exit
    assert listener.config.timeout_graceful_shutdown == (5 if is_task else None)


def test_core_refresh_finishes_while_sse_client_stays_open(tmp_path):
    import uvicorn
    from starlette.applications import Starlette
    from starlette.responses import StreamingResponse
    from starlette.routing import Route

    async def stream(request):
        async def events():
            while True:
                yield b"data: alive\n\n"
                await asyncio.sleep(0.1)

        return StreamingResponse(events(), media_type="text/event-stream")

    async def exercise():
        app = HashiRemoteApplication(hashi_root=tmp_path, supervised=True)
        app._watch_local_core = True
        app._instance_id = "TEST"
        server = uvicorn.Server(uvicorn.Config(
            Starlette(routes=[Route("/events", stream)]),
            host="127.0.0.1", port=0, log_config=None,
        ))
        app._uvicorn_server = server
        serving = asyncio.create_task(server.serve())
        writer = None
        try:
            await _wait_until(lambda: server.started)
            port = server.servers[0].sockets[0].getsockname()[1]
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"GET /events HTTP/1.1\r\nHost: localhost\r\n\r\n")
            await writer.drain()
            await asyncio.wait_for(reader.readuntil(b"data: alive"), timeout=3)
            for pid in (101, 202):
                app._observe_local_core({"health": {
                    "ok": True, "instance_id": "TEST", "kernel_pid": pid,
                }})
            assert app._restart_for_core and server.should_exit
            # The task runner cannot relaunch Remote until serve() returns.
            # Keep the client open through the entire shutdown.
            await asyncio.wait_for(asyncio.shield(serving), timeout=9)
            # _run_async also withdraws the claim before run() can return 75.
            await app._withdraw_stopped_start()
        finally:
            server.should_exit = True
            if writer is not None:
                writer.close()
                await writer.wait_closed()
            await asyncio.wait_for(serving, timeout=3)

    asyncio.run(exercise())
# HASHI-Fingerprint: hfp_10d3d6980e9c46b3abf13debbc49c6a0
