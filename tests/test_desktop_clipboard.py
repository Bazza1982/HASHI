"""Bidirectional clipboard transfer over the existing manual-desktop channel.

Covers the Worker controller (lease-gated writes, chunked file staging, pull),
the pure payload helpers, the Broker extension gate and the Core HTTP routes.
No Windows clipboard, no Worker process and no port are opened by the tests.
"""
from __future__ import annotations

import asyncio
import base64
import io
import struct
import threading
import time
from types import SimpleNamespace

import pytest
from PIL import Image

from orchestrator import desktop_api
from orchestrator.capability_broker import CapabilityBroker, CapabilityRegistration
from orchestrator.desktop_api import DesktopSessionService, register_desktop_api
from orchestrator.desktop_contract import ACTIONS, DesktopError, MAX_CLIPBOARD_IMAGE_BYTES, clipboard_name
from tools import desktop_session
from tools.desktop_session import DesktopController
from tools.windows_helper import clipboard_bridge


class Native:
    def __init__(self):
        self.calls = []
        self.locked = False

    def available(self):
        if self.locked:
            raise DesktopError("desktop_locked", 423)

    def displays(self):
        self.available()
        return [{"id": "monitor-1", "x": 0, "y": 0, "width": 1920, "height": 1080, "primary": True}], "display-one"

    def cursor(self):
        return {"visible": True, "x": 10, "y": 10}

    def capture(self, rect, size):
        return Image.new("RGB", size, "white")

    def inject(self, event):
        self.calls.append(dict(event))

    def reset(self):
        self.calls.append({"kind": "reset"})


class Clipboard:
    """Records what the Worker would have put on the Windows clipboard."""

    def __init__(self):
        self.writes = []
        self.reading = {"kind": "empty"}

    def write_text(self, text):
        self.writes.append(("text", text))

    def write_picture(self, picture):
        self.writes.append(("picture", picture))

    def write_files(self, paths):
        self.writes.append(("files", list(paths)))

    def read(self):
        return dict(self.reading)


hdrop_bytes = clipboard_bridge.hdrop_bytes


def png_bytes(size=(8, 6), colour=(12, 200, 90)):
    out = io.BytesIO()
    Image.new("RGB", size, colour).save(out, format="PNG")
    return out.getvalue()


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    now = [100.0]
    native, clipboard = Native(), Clipboard()
    controller = DesktopController(native, lambda: _lock(tmp_path), clock=lambda: now[0],
                                   watchdog=False, clipboard=clipboard)
    yield controller, native, clipboard, now, tmp_path
    controller.close()


def _lock(tmp_path):
    from tools.device_control_worker import _DeviceLock
    return _DeviceLock(tmp_path / "input.lock")


def control(controller, session="session-a", actor="owner-a", lease="lease-a"):
    return controller.handle("desktop_control", {"mode": "acquire", "lease_id": lease}, actor, session)


# --- Worker controller ---------------------------------------------------

def test_a_write_needs_the_active_control_lease(desktop):
    controller, _native, clipboard, _now, _tmp = desktop
    with pytest.raises(DesktopError, match="desktop_control_expired"):
        controller.handle("desktop_clipboard_push",
                          {"kind": "text", "text": "hello", "lease_id": "lease-a"}, "owner-a", "session-a")
    assert clipboard.writes == []

    control(controller)
    # Another actor holding a different lease can never write over this one.
    with pytest.raises(DesktopError, match="desktop_control_expired"):
        controller.handle("desktop_clipboard_push",
                          {"kind": "text", "text": "hello", "lease_id": "lease-b"}, "owner-a", "session-a")
    assert clipboard.writes == []


def test_text_is_written_and_auto_paste_presses_ctrl_v(desktop):
    controller, native, clipboard, _now, _tmp = desktop
    control(controller)
    result = controller.handle("desktop_clipboard_push",
                               {"kind": "text", "text": "你好 HASHI", "lease_id": "lease-a", "auto_paste": True},
                               "owner-a", "session-a")
    assert result == {"kind": "text", "text_length": 8, "auto_paste": True}
    assert clipboard.writes == [("text", "你好 HASHI")]
    assert native.calls == [
        {"kind": "key_down", "key": "ControlLeft"},
        {"kind": "key_down", "key": "KeyV"},
        {"kind": "key_up", "key": "KeyV"},
        {"kind": "key_up", "key": "ControlLeft"},
    ]


def test_a_picture_must_match_its_declared_mime_and_cap(desktop):
    controller, _native, clipboard, _now, _tmp = desktop
    control(controller)
    png = png_bytes()
    with pytest.raises(DesktopError, match="desktop_clipboard_invalid_image"):
        controller.handle("desktop_clipboard_push",
                          {"kind": "image", "image_base64": base64.b64encode(png).decode(), "mime": "image/jpeg",
                           "lease_id": "lease-a"}, "owner-a", "session-a")
    oversized = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\0" * (MAX_CLIPBOARD_IMAGE_BYTES + 1)).decode()
    with pytest.raises(DesktopError, match="desktop_clipboard_too_large"):
        controller.handle("desktop_clipboard_push",
                          {"kind": "image", "image_base64": oversized, "mime": "image/png",
                           "lease_id": "lease-a"}, "owner-a", "session-a")
    assert clipboard.writes == []


def test_a_picture_is_written_once_after_decoding(desktop):
    controller, _native, clipboard, _now, _tmp = desktop
    control(controller)
    png = png_bytes()
    result = controller.handle("desktop_clipboard_push",
                               {"kind": "image", "image_base64": base64.b64encode(png).decode(),
                                "mime": "image/png", "lease_id": "lease-a"}, "owner-a", "session-a")
    assert result == {"kind": "image", "mime": "image/png", "bytes": len(png), "auto_paste": False}
    assert clipboard.writes == [("picture", png)]


def test_a_file_is_staged_in_order_and_dropped_as_hdrop(desktop):
    controller, _native, clipboard, _now, tmp_path = desktop
    control(controller)
    payload = b"first-chunk|second|third"
    parts = [payload[:6], payload[6:13], payload[13:]]
    results = [controller.handle("desktop_clipboard_file",
                                 {"upload_id": "up-1", "name": "report.txt", "index": index,
                                  "data_base64": base64.b64encode(part).decode(),
                                  "last": index == len(parts) - 1, "lease_id": "lease-a"},
                                 "owner-a", "session-a")
               for index, part in enumerate(parts)]
    assert results[0] == {"received": 6, "complete": False}
    assert results[-1]["complete"] is True and results[-1]["bytes"] == len(payload)
    target = tmp_path / "Downloads" / "HASHI-Transfer" / "report.txt"
    assert target.read_bytes() == payload
    assert clipboard.writes == [("files", [str(target)])]
    assert controller.uploads == {}


def test_a_broken_upload_never_leaves_a_file_behind(desktop, monkeypatch):
    controller, _native, clipboard, _now, tmp_path = desktop
    control(controller)
    monkeypatch.setattr(desktop_session, "MAX_CLIPBOARD_FILE_BYTES", 8)
    controller.handle("desktop_clipboard_file",
                      {"upload_id": "up-2", "name": "big.bin", "index": 0,
                       "data_base64": base64.b64encode(b"123456").decode(), "lease_id": "lease-a"},
                      "owner-a", "session-a")
    with pytest.raises(DesktopError, match="desktop_clipboard_too_large"):
        controller.handle("desktop_clipboard_file",
                          {"upload_id": "up-2", "index": 1,
                           "data_base64": base64.b64encode(b"789012").decode(), "lease_id": "lease-a"},
                          "owner-a", "session-a")
    assert clipboard.writes == []
    assert not (tmp_path / "Downloads" / "HASHI-Transfer").exists()
    assert controller.uploads == {}

    # Out-of-order chunks are refused instead of being appended blindly.
    controller.handle("desktop_clipboard_file",
                      {"upload_id": "up-3", "name": "x.bin", "index": 0,
                       "data_base64": base64.b64encode(b"abc").decode(), "lease_id": "lease-a"},
                      "owner-a", "session-a")
    with pytest.raises(DesktopError, match="desktop_clipboard_upload_out_of_order"):
        controller.handle("desktop_clipboard_file",
                          {"upload_id": "up-3", "index": 2,
                           "data_base64": base64.b64encode(b"def").decode(), "lease_id": "lease-a"},
                          "owner-a", "session-a")


def test_an_abandoned_upload_is_reclaimed_without_a_new_one(desktop):
    """A dropped transfer is reclaimed by the periodic sweep, not by the next upload."""
    controller, _native, _clipboard, now, _tmp = desktop
    control(controller)
    controller.handle("desktop_clipboard_file",
                      {"upload_id": "up-abandoned", "name": "big.bin", "index": 0,
                       "data_base64": base64.b64encode(b"half").decode(), "lease_id": "lease-a"},
                      "owner-a", "session-a")
    staged = controller.uploads["up-abandoned"]["directory"]
    assert staged.exists()
    now[0] += 601.0  # past CLIPBOARD_UPLOAD_TTL, and no further chunk arrives
    controller.expire()
    assert controller.uploads == {}
    assert not staged.exists()


@pytest.mark.parametrize("name", ["../escape.bin", "sub/dir.bin", "sub\\dir.bin", "CON", "trailing."])
def test_a_dangerous_file_name_never_leaves_the_transfer_folder(desktop, name):
    controller, _native, clipboard, _now, tmp_path = desktop
    control(controller)
    with pytest.raises(DesktopError, match="desktop_clipboard_invalid_name"):
        controller.handle("desktop_clipboard_file",
                          {"upload_id": "up-4", "name": name, "index": 0,
                           "data_base64": base64.b64encode(b"x").decode(), "lease_id": "lease-a"},
                          "owner-a", "session-a")
    assert clipboard.writes == []
    assert list(tmp_path.rglob("escape.bin")) == []


def test_a_second_file_with_the_same_name_does_not_overwrite(desktop):
    controller, _native, clipboard, _now, tmp_path = desktop
    control(controller)
    for upload in ("up-5", "up-6"):
        controller.handle("desktop_clipboard_file",
                          {"upload_id": upload, "name": "same.txt", "index": 0,
                           "data_base64": base64.b64encode(upload.encode()).decode(),
                           "last": True, "lease_id": "lease-a"}, "owner-a", "session-a")
    folder = tmp_path / "Downloads" / "HASHI-Transfer"
    assert sorted(path.name for path in folder.iterdir()) == ["same (1).txt", "same.txt"]
    assert [write[1] for write in clipboard.writes] == [[str(folder / "same.txt")],
                                                        [str(folder / "same (1).txt")]]


def test_pull_returns_what_the_remote_clipboard_holds(desktop):
    controller, _native, clipboard, _now, _tmp = desktop
    control(controller)
    clipboard.reading = {"kind": "text", "text": "from the remote"}
    assert controller.handle("desktop_clipboard_pull", {"lease_id": "lease-a"},
                             "owner-a", "session-a") == clipboard.reading
    clipboard.reading = {"kind": "files", "files": ["a.txt"]}
    assert controller.handle("desktop_clipboard_pull", {"lease_id": "lease-a"},
                             "owner-a", "session-a")["files"] == ["a.txt"]


def test_a_pull_needs_the_active_control_lease(desktop):
    """The whiteboard binds clipboard reads to the same lease as remote input."""
    controller, _native, clipboard, now, _tmp = desktop
    clipboard.reading = {"kind": "text", "text": "private"}
    with pytest.raises(DesktopError, match="desktop_control_expired"):
        controller.handle("desktop_clipboard_pull", {"lease_id": "lease-a"}, "owner-a", "session-a")
    control(controller)
    assert controller.handle("desktop_clipboard_pull", {"lease_id": "lease-a"},
                             "owner-a", "session-a")["text"] == "private"
    with pytest.raises(DesktopError, match="desktop_control_expired"):
        controller.handle("desktop_clipboard_pull", {"lease_id": "lease-b"}, "owner-a", "session-a")
    now[0] += 31.0  # past CONTROL_TTL
    with pytest.raises(DesktopError, match="desktop_control_expired"):
        controller.handle("desktop_clipboard_pull", {"lease_id": "lease-a"}, "owner-a", "session-a")


# --- Pure payload helpers (no Windows) -----------------------------------

def test_hdrop_payload_round_trips_wide_paths():
    payload = hdrop_bytes([r"C:\Users\B\Downloads\HASHI-Transfer\a.txt"])
    assert clipboard_bridge.hdrop_names(payload) == ["a.txt"]
    with pytest.raises(DesktopError, match="desktop_clipboard_invalid_file"):
        hdrop_bytes(["relative.txt"])
    with pytest.raises(DesktopError, match="desktop_clipboard_invalid_file"):
        hdrop_bytes([r"C:\a" + "\0" + "b.txt"])


def test_dib_round_trip_preserves_pixels():
    picture = png_bytes((5, 4), (10, 20, 30))
    dib = clipboard_bridge.dib_bytes(picture)
    png, width, height = clipboard_bridge.png_from_dib(dib)
    assert (width, height) == (5, 4)
    with Image.open(io.BytesIO(png)) as image:
        assert image.convert("RGB").getpixel((0, 0)) == (10, 20, 30)
    with pytest.raises(DesktopError, match="desktop_clipboard_invalid_image"):
        clipboard_bridge.dib_bytes(b"not a picture")


def test_a_bitfields_bitmap_is_decoded_from_its_masks():
    """A 40-byte BI_BITFIELDS header carries its masks before the pixels."""
    header = clipboard_bridge.BITMAPINFOHEADER
    masks = clipboard_bridge.CHANNEL_MASKS
    dib = (header.pack(40, 1, 1, 1, 32, 3, 4, 0, 0, 0, 0)
           + masks.pack(0x00FF0000, 0x0000FF00, 0x000000FF) + bytes([51, 34, 17, 0]))
    png, width, height = clipboard_bridge.png_from_dib(dib)
    assert (width, height) == (1, 1)
    with Image.open(io.BytesIO(png)) as image:
        assert image.convert("RGB").getpixel((0, 0)) == (17, 34, 51)
    # The masks, not an assumption, decide the channel order.
    swapped = (header.pack(40, 1, 1, 1, 32, 3, 4, 0, 0, 0, 0)
               + masks.pack(0x000000FF, 0x0000FF00, 0x00FF0000) + bytes([17, 34, 51, 0]))
    png, _width, _height = clipboard_bridge.png_from_dib(swapped)
    with Image.open(io.BytesIO(png)) as image:
        assert image.convert("RGB").getpixel((0, 0)) == (17, 34, 51)
    # Sub-byte masks (10-bit HDR) are refused instead of being mis-read.
    narrow = (header.pack(40, 1, 1, 1, 32, 3, 4, 0, 0, 0, 0)
              + masks.pack(0x3FF00000, 0x000FFC00, 0x000003FF) + bytes(4))
    with pytest.raises(DesktopError, match="desktop_clipboard_failed"):
        clipboard_bridge.png_from_dib(narrow)


def test_clipboard_names_are_plain_file_names():
    assert clipboard_name("报告 final.pdf") == "报告 final.pdf"
    for bad in ("", "  ", ".", "..", "a/b", "a\\b", "a:b", "x.", "NUL.txt".replace(".txt", "")):
        with pytest.raises(DesktopError):
            clipboard_name(bad)


# --- Win32 clipboard ownership -------------------------------------------

class _Fn:
    def __init__(self, result=True):
        self.result, self.calls = result, []
        self.argtypes, self.restype = None, None

    def __call__(self, *args):
        self.calls.append(args)
        return self.result


def fresh_owner_state(monkeypatch):
    """Put the module back to 'no owner window yet' and pretend we are on Windows."""
    from tools.windows_helper import win32
    monkeypatch.setattr(win32, "_CLIPBOARD_OWNER", {"hwnd": 0, "thread": None})
    monkeypatch.setattr(win32, "_CLIPBOARD_OWNER_GUARD", threading.Lock())
    monkeypatch.setattr(win32, "AVAILABLE", True)
    return win32


class Pump:
    """A message pump that keeps its window's thread alive until released."""

    def __init__(self):
        self.release = threading.Event()

    def __call__(self):
        self.release.wait(10.0)


class CountingCreate:
    """CreateWindowExW that hands out a different window each time."""

    def __init__(self, *handles):
        self.handles, self.calls = list(handles), []

    def __call__(self, *args):
        self.calls.append(args)
        return self.handles[len(self.calls) - 1] if len(self.calls) <= len(self.handles) else 0


def test_the_clipboard_is_opened_on_a_window_this_process_owns(monkeypatch):
    """EmptyClipboard(owner=NULL) makes every SetClipboardData fail."""
    win32 = fresh_owner_state(monkeypatch)
    opened, pump = _Fn(True), Pump()
    monkeypatch.setattr(win32, "user32", SimpleNamespace(OpenClipboard=opened, CloseClipboard=_Fn(True),
                                                        CreateWindowExW=CountingCreate(0x1234)))
    monkeypatch.setattr(win32, "_clipboard_message_pump", pump)
    try:
        with win32._open_clipboard():
            pass
    finally:
        pump.release.set()
    # Old code opened with NULL, which leaves SetClipboardData with no owner.
    assert [call[0] for call in opened.calls] == [0x1234]


def test_the_owner_window_outlives_the_request_thread_that_first_needs_it(monkeypatch):
    """The Worker serves each request on a new thread; a window dies with its thread."""
    win32 = fresh_owner_state(monkeypatch)
    create, pump = CountingCreate(0x7777), Pump()
    monkeypatch.setattr(win32, "user32", SimpleNamespace(CreateWindowExW=create))
    monkeypatch.setattr(win32, "_clipboard_message_pump", pump)
    first = []
    requester = threading.Thread(target=lambda: first.append(win32.clipboard_owner()))
    try:
        requester.start()
        requester.join()
        # A later request runs on another thread and must get a live owner.
        assert win32.clipboard_owner() == 0x7777
        assert first == [0x7777]
        assert len(create.calls) == 1
        assert create.calls[0][8] is win32.HWND_MESSAGE
        owner_thread = win32._CLIPBOARD_OWNER["thread"]
        assert owner_thread is not requester and owner_thread.is_alive()
    finally:
        pump.release.set()


def test_a_dead_owner_thread_is_replaced_instead_of_reused(monkeypatch):
    """A stale window handle is unusable, so it must never be handed out again."""
    win32 = fresh_owner_state(monkeypatch)
    create, pump = CountingCreate(0x1111, 0x2222), Pump()
    monkeypatch.setattr(win32, "user32", SimpleNamespace(CreateWindowExW=create))
    monkeypatch.setattr(win32, "_clipboard_message_pump", pump)
    assert win32.clipboard_owner() == 0x1111
    first = win32._CLIPBOARD_OWNER["thread"]
    pump.release.set()
    first.join(5.0)
    assert not first.is_alive()
    assert win32.clipboard_owner() == 0x2222
    assert len(create.calls) == 2


def test_a_missing_owner_window_fails_instead_of_opening_null(monkeypatch):
    win32 = fresh_owner_state(monkeypatch)
    monkeypatch.setattr(win32, "user32", SimpleNamespace(CreateWindowExW=_Fn(0)))
    with pytest.raises(OSError):
        win32.clipboard_owner()
    assert win32._CLIPBOARD_OWNER["hwnd"] == 0


# --- Broker + Core routes ------------------------------------------------

def make_broker(tmp_path, controller, actions=None, transport=None):
    broker = CapabilityBroker(SimpleNamespace(
        global_cfg=SimpleNamespace(instance_id="TEST"),
        paths=SimpleNamespace(bridge_home=tmp_path, instance_id="TEST")))
    registration = CapabilityRegistration(
        "cap-a", "computer_control", "TEST", "device-a", "user-a", "windows", "http",
        "http://127.0.0.1:19111", 1, tuple(actions if actions is not None else ACTIONS | {"click"}),
        123, "generation-a", "key-a", time.time(), time.time() + 60)
    broker._records[registration.capability_id] = (registration, "private")

    async def relay(reg, token, payload, timeout):
        result = controller.handle(payload["action"], payload["args"], payload["actor"]["id"],
                                   payload["desktop_session_id"])
        return {"ok": True, "identity": payload["identity"],
                "worker_generation": reg.worker_generation, "result": result}

    broker.set_transport_for_testing(transport or relay)
    return broker, registration


async def open_session(service):
    targets = await service.run("owner-a", {"operation": "targets", "client_id": "client-a"})
    opened = await service.run("owner-a", {"operation": "open", "client_id": "client-a",
                                          "target": targets["targets"][0]})
    return opened["session_id"]


async def test_the_service_pins_owner_and_client_for_clipboard(desktop, tmp_path):
    controller, _native, clipboard, _now, _tmp = desktop
    broker, _ = make_broker(tmp_path, controller)
    service = DesktopSessionService(lambda: broker)
    sid = await open_session(service)
    control(controller, session=sid)
    base = {"session_id": sid, "client_id": "client-a", "lease_id": "lease-a"}
    with pytest.raises(DesktopError, match="desktop_session_forbidden"):
        await service.clipboard_push("owner-b", {**base, "kind": "text", "text": "x"})
    with pytest.raises(DesktopError, match="desktop_session_forbidden"):
        await service.clipboard_push("owner-a", {**base, "client_id": "other", "kind": "text", "text": "x"})
    with pytest.raises(DesktopError, match="desktop_invalid_fields"):
        await service.clipboard_pull("owner-a", {"session_id": sid, "client_id": "client-a"})
    with pytest.raises(DesktopError, match="desktop_session_expired"):
        await service.clipboard_pull("owner-a", {"session_id": "session-nope", "client_id": "client-a",
                                                "lease_id": "lease-a"})
    assert clipboard.writes == []
    result = await service.clipboard_push("owner-a", {**base, "kind": "text", "text": "pinned"})
    assert result == {"kind": "text", "text_length": 6, "auto_paste": False}
    assert clipboard.writes == [("text", "pinned")]


async def test_the_service_chunks_a_file_for_the_worker(desktop, tmp_path, monkeypatch):
    controller, _native, clipboard, _now, _tmp = desktop
    broker, _ = make_broker(tmp_path, controller)
    service = DesktopSessionService(lambda: broker)
    sid = await open_session(service)
    control(controller, session=sid)
    monkeypatch.setattr(desktop_api, "CLIPBOARD_CHUNK_BYTES", 4)
    payload = b"abcdefghij"
    seen = []
    original = broker.invoke_desktop

    async def spy(pin, **kwargs):
        seen.append((kwargs["operation"], dict(kwargs["args"])))
        return await original(pin, **kwargs)

    broker.invoke_desktop = spy
    result = await service.clipboard_file("owner-a", {"session_id": sid, "client_id": "client-a",
                                                      "lease_id": "lease-a", "name": "ten.bin"},
                                           io.BytesIO(payload), len(payload))
    assert result == {"kind": "file", "name": "ten.bin", "bytes": 10, "auto_paste": False}
    chunks = [args for operation, args in seen if operation == "desktop_clipboard_file"]
    assert [chunk["index"] for chunk in chunks] == [0, 1, 2]
    assert [chunk["last"] for chunk in chunks] == [False, False, True]
    assert {chunk["upload_id"] for chunk in chunks} == {chunks[0]["upload_id"]}
    assert b"".join(base64.b64decode(chunk["data_base64"]) for chunk in chunks) == payload
    assert clipboard.writes[0][0] == "files" and clipboard.writes[0][1][0].endswith("ten.bin")


async def test_a_worker_without_clipboard_actions_is_reported(desktop, tmp_path):
    controller, _native, _clipboard, _now, _tmp = desktop
    broker, _ = make_broker(tmp_path, controller, actions={"desktop_info", "desktop_frame",
                                                          "desktop_view", "desktop_control",
                                                          "desktop_input", "desktop_close"})
    pin = broker.desktop_targets()[0]
    with pytest.raises(DesktopError, match="desktop_clipboard_unsupported"):
        await broker.invoke_desktop(pin, actor_id="owner-a", session_id="session-a",
                                    operation="desktop_clipboard_pull", args={})


async def test_http_routes_push_text_pull_and_refuse_oversize(desktop, tmp_path, monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    controller, _native, clipboard, _now, _tmp = desktop
    broker, _ = make_broker(tmp_path, controller)
    api = SimpleNamespace(app=web.Application(), orchestrator=SimpleNamespace(capability_broker=broker),
                          admin_token="tok", global_config=SimpleNamespace(desktop_enabled=True),
                          _is_governed_profile=lambda: False,
                          _check_admin_auth=lambda request: request.headers.get("X-Workbench-Token") == "tok",
                          _v1_owner_id=lambda request: "owner-a")
    register_desktop_api(api)
    headers = {"X-Workbench-Token": "tok"}
    async with TestClient(TestServer(api.app)) as client:
        targets = await (await client.post("/api/v1/desktop/operation",
                                           json={"operation": "targets", "client_id": "client-a"},
                                           headers=headers)).json()
        opened = await (await client.post("/api/v1/desktop/operation",
                                          json={"operation": "open", "client_id": "client-a",
                                                "target": targets["targets"][0]},
                                          headers=headers)).json()
        sid = opened["session_id"]
        lease = (await (await client.post("/api/v1/desktop/operation",
                                          json={"operation": "control", "mode": "acquire",
                                                "client_id": "client-a", "session_id": sid},
                                          headers=headers)).json())["lease_id"]

        pushed = await client.post("/api/v1/desktop/clipboard/push",
                                   json={"session_id": sid, "client_id": "client-a", "lease_id": lease,
                                         "kind": "text", "text": "from the workbench"},
                                   headers=headers)
        assert pushed.status == 200 and (await pushed.json())["ok"] is True
        assert clipboard.writes == [("text", "from the workbench")]

        clipboard.reading = {"kind": "text", "text": "remote side"}
        pulled = await client.post("/api/v1/desktop/clipboard/pull",
                                   json={"session_id": sid, "client_id": "client-a", "lease_id": lease},
                                   headers=headers)
        assert pulled.status == 200 and (await pulled.json())["text"] == "remote side"

        file_pushed = await client.post(
            f"/api/v1/desktop/clipboard/push?session_id={sid}&client_id=client-a&lease_id={lease}"
            "&name=notes.txt",
            data=b"hello file", headers={**headers, "Content-Type": "application/octet-stream"})
        assert file_pushed.status == 200
        assert clipboard.writes[-1][1][0].endswith("notes.txt")
        assert (tmp_path / "Downloads" / "HASHI-Transfer" / "notes.txt").read_bytes() == b"hello file"

        monkeypatch.setattr(desktop_api, "MAX_CLIPBOARD_FILE_BYTES", 4)
        too_big = await client.post(
            f"/api/v1/desktop/clipboard/push?session_id={sid}&client_id=client-a&lease_id={lease}"
            "&name=big.bin",
            data=b"0123456789", headers={**headers, "Content-Type": "application/octet-stream"})
        assert too_big.status == 413
        assert (await too_big.json())["error_code"] == "desktop_clipboard_too_large"

        bad_name = await client.post(
            f"/api/v1/desktop/clipboard/push?session_id={sid}&client_id=client-a&lease_id={lease}"
            "&name=..%2Fescape.bin",
            data=b"x", headers={**headers, "Content-Type": "application/octet-stream"})
        assert bad_name.status == 400
        assert not list(tmp_path.rglob("escape.bin"))


async def test_a_file_survives_a_heartbeat_renewing_the_lease_between_chunks(desktop, tmp_path):
    """A 50 MB file takes longer than one 30 s lease; the heartbeat must get in.

    The Worker serves every chunk on its own request, and each chunk is gated by
    the control lease. Relaying the whole file under one session lock would keep
    the heartbeat out until the last chunk, so chunk 8 would be refused as
    ``desktop_control_expired`` (the reviewer's fixture). The clock advances 4 s
    per 4 MB chunk instead of sleeping.
    """
    controller, _native, clipboard, now, _tmp = desktop
    chunks, beats = [], []

    async def slow_link(reg, token, payload, timeout):
        if payload["action"] == "desktop_clipboard_file":
            chunks.append((payload["args"]["index"], payload["args"]["lease_id"]))
            now[0] += 4.0
        await asyncio.sleep(0)          # let a waiting heartbeat run between chunks
        result = controller.handle(payload["action"], payload["args"], payload["actor"]["id"],
                                   payload["desktop_session_id"])
        return {"ok": True, "identity": payload["identity"],
                "worker_generation": reg.worker_generation, "result": result}

    broker, _ = make_broker(tmp_path, controller, transport=slow_link)
    service = DesktopSessionService(lambda: broker)
    sid = await open_session(service)
    now[0] = 100.0
    lease = (await service.run("owner-a", {"operation": "control", "mode": "acquire",
                                           "client_id": "client-a", "session_id": sid}))["lease_id"]
    assert controller.deadline == 130.0

    stop = asyncio.Event()

    async def keep_alive():
        while not stop.is_set():
            beats.append(await service.run("owner-a", {"operation": "control", "mode": "heartbeat",
                                                       "client_id": "client-a", "session_id": sid,
                                                       "lease_id": lease}))
            await asyncio.sleep(0)

    keeper = asyncio.create_task(keep_alive())
    payload = b"z" * (10 * 4 * 1024 * 1024)          # ten chunks, 40 s of transfer
    try:
        result = await service.clipboard_file(
            "owner-a", {"session_id": sid, "client_id": "client-a", "lease_id": lease,
                        "name": "ten.bin"}, io.BytesIO(payload), len(payload))
    finally:
        stop.set()
        await keeper
    assert result == {"kind": "file", "name": "ten.bin", "bytes": len(payload), "auto_paste": False}
    assert clipboard.writes[-1][1][0].endswith("ten.bin")
    # Chunks keep their order and every chunk is validated against the same lease.
    assert [index for index, _ in chunks] == list(range(len(chunks)))
    assert {seen for _, seen in chunks} == {lease}
    assert beats, "the heartbeat must reach the Worker while the file is still moving"
    assert controller.deadline > 130.0               # renewed past the first lease
