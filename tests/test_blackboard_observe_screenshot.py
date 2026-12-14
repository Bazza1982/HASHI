"""Blackboard M2: observe asks the page showing the board for one picture.

Card 0e7d9182. A screenshot is the only part of an observe that waits on
rendering, so it is opt-in, bounded, and answered by the Workbench that serves
this instance. Without a page the answer is ``null`` plus the reason the page
gave, and an ordinary observe never asks at all.
"""

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

from orchestrator.blackboard import BlackboardStore, execute_tool

BOARD_INSTANCE = "msi"
TOKEN = "tok-1"
PICTURE = "data:image/png;base64,AAAA"


def _config(tmp_path: Path, instance_id: str = BOARD_INSTANCE):
    return SimpleNamespace(bridge_home=tmp_path, instance_id=instance_id)


def _context(tmp_path: Path):
    store = SimpleNamespace(
        resolve_primary_session=lambda **kwargs: {"session_id": "ses_primary"}
    )
    runtime = SimpleNamespace(
        name="yun", session_store=store, global_config=_config(tmp_path)
    )
    return {
        "agent_name": "yun",
        "owner_id": "user:1",
        "global_config": _config(tmp_path),
        "_runtime": runtime,
    }


def _board(tmp_path: Path) -> dict:
    store = BlackboardStore(tmp_path / "state" / "blackboards")
    return store.create(
        "user:1",
        instance=BOARD_INSTANCE,
        agent="yun",
        session_id="ses_primary",
        title="Plan",
        html="<p>a</p>",
    )


class _Workbench(BaseHTTPRequestHandler):
    calls: list = []
    answer: dict = {}
    status = 200

    def do_POST(self):  # noqa: N802 - the BaseHTTPRequestHandler contract
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        type(self).calls.append(
            {
                "path": self.path,
                "body": body,
                "token": self.headers.get("x-workbench-token"),
            }
        )
        payload = json.dumps(type(self).answer).encode("utf-8")
        self.send_response(type(self).status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # keep the pytest output readable
        pass


@contextmanager
def _workbench(tmp_path: Path, answer: dict, *, status: int = 200):
    _Workbench.calls = []
    _Workbench.answer = answer
    _Workbench.status = status
    server = HTTPServer(("127.0.0.1", 0), _Workbench)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = "http://127.0.0.1:%d" % server.server_address[1]
        (tmp_path / "state").mkdir(parents=True, exist_ok=True)
        # The capture route belongs to the Workbench front-end, not to the
        # Backend API the ``workbench`` entry names.
        (tmp_path / "state" / "service_endpoints.json").write_text(
            json.dumps(
                {"services": {"workbench_frontend": {"base_url": base_url}}}
            ),
            encoding="utf-8",
        )
        (tmp_path / "secrets.json").write_text(
            json.dumps({"workbench_admin_token": TOKEN}), encoding="utf-8"
        )
        yield _Workbench.calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _observe(tmp_path: Path, board: dict, **arguments) -> dict:
    payload = {"blackboard_id": board["blackboard_id"], **arguments}
    return json.loads(
        execute_tool("blackboard_observe", payload, audit_context=_context(tmp_path))
    )


def test_observe_carries_the_picture_the_open_page_took(tmp_path: Path):
    board = _board(tmp_path)
    with _workbench(
        tmp_path, {"ok": True, "status": "ready", "screenshot": PICTURE}
    ) as calls:
        observed = _observe(tmp_path, board, include_screenshot=True)

    assert observed["ok"] is True
    assert observed["screenshot"] == PICTURE
    assert observed["screenshot_reason"] == ""
    assert len(calls) == 1
    assert calls[0]["path"] == f"/api/v1/blackboards/{board['blackboard_id']}/capture"
    assert calls[0]["body"] == {"instance": BOARD_INSTANCE}
    assert calls[0]["token"] == TOKEN


def test_a_board_nobody_is_showing_answers_with_the_reason(tmp_path: Path):
    board = _board(tmp_path)
    with _workbench(
        tmp_path, {"ok": False, "status": "board_not_open", "screenshot": None}
    ) as calls:
        observed = _observe(tmp_path, board, include_screenshot=True)

    assert observed["screenshot"] is None
    assert observed["screenshot_reason"] == "board_not_open"
    assert len(calls) == 1


def test_an_ordinary_observe_never_asks_the_page(tmp_path: Path):
    board = _board(tmp_path)
    with _workbench(
        tmp_path, {"ok": True, "status": "ready", "screenshot": PICTURE}
    ) as calls:
        observed = _observe(tmp_path, board)

    assert observed["screenshot"] is None
    assert "screenshot_reason" not in observed
    assert calls == []


def test_without_a_workbench_the_observe_still_answers(tmp_path: Path):
    board = _board(tmp_path)

    # No endpoint file at all: nothing to ask.
    without = _observe(tmp_path, board, include_screenshot=True)
    assert without["screenshot"] is None
    assert without["screenshot_reason"] == "workbench_unavailable"

    # A front-end that nobody listens on: answered, not raised.
    (tmp_path / "state" / "service_endpoints.json").write_text(
        json.dumps(
            {"services": {"workbench_frontend": {"base_url": "http://127.0.0.1:9"}}}
        ),
        encoding="utf-8",
    )
    unreachable = _observe(tmp_path, board, include_screenshot=True)
    assert unreachable["screenshot"] is None
    assert unreachable["screenshot_reason"] == "workbench_unreachable"

def test_the_reason_the_page_gave_survives_the_agent_entry(tmp_path: Path):
    """Page answered but could not capture: the Agent must hear why.

    Workbench answers one call with status "ready" (the page did answer) and a
    separate "reason" for the missing picture. Folding them together sent
    "ready" to the Agent, which reads as "a picture is attached".
    """
    board = _board(tmp_path)
    with _workbench(
        tmp_path,
        {
            "ok": False,
            "status": "ready",
            "screenshot": None,
            "reason": "not_capturable",
        },
    ) as calls:
        observed = _observe(tmp_path, board, include_screenshot=True)

    assert observed["screenshot"] is None
    assert observed["screenshot_reason"] == "not_capturable"
    assert len(calls) == 1


def test_a_backend_api_endpoint_is_never_mistaken_for_the_capture_host(tmp_path):
    """Aiming capture at the Backend API is what reported workbench_unreachable."""

    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    # Exactly the registry a live instance writes: ``workbench`` is the Backend
    # API, which serves no capture route at all.
    (tmp_path / "state" / "service_endpoints.json").write_text(
        json.dumps({"services": {"workbench": {"base_url": "http://127.0.0.1:9"}}}),
        encoding="utf-8",
    )
    board = _board(tmp_path)

    result = _observe(tmp_path, board, include_screenshot=True)

    assert result["screenshot"] is None
    # Honest: nothing was configured to capture, so nothing was claimed to be
    # unreachable either.
    assert result["screenshot_reason"] == "workbench_unavailable"


def test_the_configured_front_end_url_is_used_when_nothing_is_published(tmp_path):
    """An instance may name the front-end directly instead of publishing it."""

    _Workbench.calls = []
    _Workbench.answer = {"status": "ready", "screenshot": PICTURE}
    _Workbench.status = 200
    server = HTTPServer(("127.0.0.1", 0), _Workbench)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = "http://127.0.0.1:%d" % server.server_address[1]
        (tmp_path / "agents.json").write_text(
            json.dumps({"global": {"workbench_frontend_url": base_url}}),
            encoding="utf-8",
        )
        board = _board(tmp_path)

        result = _observe(tmp_path, board, include_screenshot=True)

        assert result["screenshot"], result
        assert [call["path"] for call in _Workbench.calls] == [
            "/api/v1/blackboards/%s/capture" % board["blackboard_id"]
        ]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_the_front_end_endpoint_is_published_from_configuration(tmp_path: Path):
    """The registry entry has to name the front-end, not the Backend API."""

    from orchestrator.service_endpoints import ServiceEndpointRegistry
    from orchestrator.service_manager import ServiceManager

    class _Paths:
        instance_id = "MSI"
        bridge_home = tmp_path

    class _Kernel:
        paths = _Paths()

    kernel = _Kernel()
    registry = ServiceEndpointRegistry(kernel)
    kernel.endpoint_registry = registry
    manager = ServiceManager(kernel)

    class _Cfg:
        instance_id = "MSI"
        workbench_frontend_url = "http://192.168.0.211:3001"

    manager._publish_workbench_frontend(_Cfg())

    published = registry.snapshot()["services"]
    assert published["workbench_frontend"]["base_url"] == "http://192.168.0.211:3001"
    assert "workbench" not in published


TINY_PNG = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _write_endpoint(tmp_path: Path, base_url: str) -> None:
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "service_endpoints.json").write_text(
        json.dumps({"services": {"workbench_frontend": {"base_url": base_url}}}),
        encoding="utf-8",
    )


def test_a_malformed_front_end_address_only_disables_capture(tmp_path: Path):
    """A bad address answers "unavailable"; the board itself still comes back."""

    board = _board(tmp_path)
    _write_endpoint(tmp_path, "http://127.0.0.1:notaport")

    observed = _observe(tmp_path, board, include_screenshot=True)

    assert observed["ok"] is True
    assert observed["screenshot"] is None
    assert observed["screenshot_reason"] == "workbench_unavailable"
    assert observed["blackboard_id"] == board["blackboard_id"]
    assert "error" not in observed


def test_a_malformed_configuration_address_never_becomes_a_capture_host(
    tmp_path: Path,
):
    board = _board(tmp_path)
    (tmp_path / "agents.json").write_text(
        json.dumps({"global": {"workbench_frontend_url": "http://[bad"}}),
        encoding="utf-8",
    )

    observed = _observe(tmp_path, board, include_screenshot=True)

    assert observed["ok"] is True
    assert observed["screenshot"] is None
    assert observed["screenshot_reason"] == "workbench_unavailable"


def test_a_malformed_front_end_url_never_stops_startup_publication(tmp_path: Path):
    from orchestrator.service_endpoints import ServiceEndpointRegistry
    from orchestrator.service_manager import ServiceManager

    class _Paths:
        instance_id = "MSI"
        bridge_home = tmp_path

    class _Kernel:
        paths = _Paths()

    kernel = _Kernel()
    registry = ServiceEndpointRegistry(kernel)
    kernel.endpoint_registry = registry
    manager = ServiceManager(kernel)

    class _Cfg:
        instance_id = "MSI"
        workbench_frontend_url = "http://[bad"

    manager._publish_workbench_frontend(_Cfg())  # must not raise

    services = registry.snapshot()["services"]
    assert "workbench_frontend" not in services


async def test_the_tool_boundary_hands_the_picture_over_as_an_image_block(
    tmp_path: Path,
):
    from tools.registry import ToolRegistry

    board = _board(tmp_path)
    with _workbench(tmp_path, {"ok": True, "status": "ready", "screenshot": TINY_PNG}):
        registry = ToolRegistry(
            allowed_tools=["*"],
            access_root=tmp_path,
            workspace_dir=tmp_path,
            secrets={},
            audit_context=_context(tmp_path),
        )
        result = await registry.execute(
            "blackboard_observe",
            {"blackboard_id": board["blackboard_id"], "include_screenshot": True},
        )

    content = result.content or []
    kinds = [part.get("type") for part in content]
    assert "image" in kinds and "text" in kinds, content
    image = next(part for part in content if part.get("type") == "image")
    assert image["mimeType"] == "image/png"
    assert image["data"]
    status_text = next(part for part in content if part.get("type") == "text")["text"]
    assert '"screenshot_attached": true' in status_text
    assert "data:image" not in status_text
    assert board["blackboard_id"] in status_text


async def test_a_picture_that_cannot_be_typed_degrades_to_status_text(tmp_path: Path):
    from tools.blackboard_tools import execute_blackboard_tool

    board = _board(tmp_path)
    with _workbench(tmp_path, {"ok": True, "status": "ready", "screenshot": PICTURE}):
        answer = await execute_blackboard_tool(
            "blackboard_observe",
            {"blackboard_id": board["blackboard_id"], "include_screenshot": True},
            audit_context=_context(tmp_path),
        )

    assert isinstance(answer, str)
    payload = json.loads(answer)
    assert payload["screenshot"] is None
    assert payload["screenshot_reason"] == "screenshot_unavailable"
    assert "data:image" not in answer


def test_a_lan_front_end_address_never_receives_the_admin_token(tmp_path: Path):
    from unittest import mock

    from orchestrator.blackboard import _is_loopback_frontend_url

    assert _is_loopback_frontend_url("http://127.0.0.1:3001")
    assert _is_loopback_frontend_url("http://localhost:3001")
    assert _is_loopback_frontend_url("http://[::1]:3001")
    assert not _is_loopback_frontend_url("http://192.168.50.20:3001")

    board = _board(tmp_path)
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "service_endpoints.json").write_text(
        json.dumps(
            {
                "services": {
                    "workbench_frontend": {"base_url": "http://192.168.50.20:3001"}
                }
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "secrets.json").write_text(
        json.dumps({"workbench_admin_token": TOKEN}), encoding="utf-8"
    )
    seen: list = []

    def _refuse(request, *args, **kwargs):
        seen.append(getattr(request, "full_url", request))
        raise AssertionError("a LAN address must never be asked for a picture")

    with mock.patch("urllib.request.urlopen", _refuse):
        observed = _observe(tmp_path, board, include_screenshot=True)

    assert seen == []
    assert observed["ok"] is True
    assert observed["screenshot"] is None
    assert observed["screenshot_reason"] == "workbench_unavailable"

def test_a_redirect_never_carries_the_admin_token_off_the_loopback_endpoint(
    tmp_path: Path,
):
    """urllib's default handler replays the headers at whatever a 3xx names.

    The capture request carries the admin token, and the endpoint check only
    vouches for the first hop. A loopback answer that redirects elsewhere must
    therefore be refused outright, not followed with the credential.
    """
    board = _board(tmp_path)
    sink_calls: list = []

    class _Sink(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - a 302 turns the POST into a GET
            sink_calls.append(
                {"path": self.path, "token": self.headers.get("x-workbench-token")}
            )
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def do_POST(self):  # noqa: N802 - the BaseHTTPRequestHandler contract
            length = int(self.headers.get("content-length") or 0)
            self.rfile.read(length)
            sink_calls.append(
                {"path": self.path, "token": self.headers.get("x-workbench-token")}
            )
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    sink = HTTPServer(("127.0.0.1", 0), _Sink)
    sink_thread = threading.Thread(target=sink.serve_forever, daemon=True)
    sink_thread.start()
    sink_base = "http://127.0.0.1:%d" % sink.server_address[1]

    class _Redirect(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - the BaseHTTPRequestHandler contract
            length = int(self.headers.get("content-length") or 0)
            self.rfile.read(length)
            self.send_response(302)
            self.send_header("location", sink_base + "/leak")
            self.send_header("content-length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    redirector = HTTPServer(("127.0.0.1", 0), _Redirect)
    redirect_thread = threading.Thread(target=redirector.serve_forever, daemon=True)
    redirect_thread.start()
    try:
        (tmp_path / "state").mkdir(parents=True, exist_ok=True)
        (tmp_path / "state" / "service_endpoints.json").write_text(
            json.dumps(
                {
                    "services": {
                        "workbench_frontend": {
                            "base_url": "http://127.0.0.1:%d"
                            % redirector.server_address[1]
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        (tmp_path / "secrets.json").write_text(
            json.dumps({"workbench_admin_token": TOKEN}), encoding="utf-8"
        )
        observed = _observe(tmp_path, board, include_screenshot=True)
    finally:
        for server, thread in ((redirector, redirect_thread), (sink, sink_thread)):
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
    assert observed["screenshot"] is None
    assert observed["screenshot_reason"] == "workbench_unreachable"
    assert sink_calls == []
