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
        (tmp_path / "state" / "service_endpoints.json").write_text(
            json.dumps({"services": {"workbench": {"base_url": base_url}}}),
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

    # An endpoint that nobody listens on: answered, not raised.
    (tmp_path / "state" / "service_endpoints.json").write_text(
        json.dumps({"services": {"workbench": {"base_url": "http://127.0.0.1:9"}}}),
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
