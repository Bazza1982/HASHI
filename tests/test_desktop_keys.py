"""The desktop key table is the single source for acceptance and injection."""

from __future__ import annotations

import pytest

from orchestrator.desktop_contract import DesktopError, validate_input
from orchestrator.desktop_keys import KEY_NAMES, key_code

FRAME = {"frame_id": "frame-1", "view_revision": "view-1"}


def accepted(key: str) -> dict:
    return validate_input({"seq": 1, "kind": "key_down", "key": key, **FRAME})


def test_every_accepted_key_injects_a_plausible_virtual_key():
    for name in KEY_NAMES:
        virtual_key, extended = key_code(name)
        assert isinstance(virtual_key, int) and 0 < virtual_key <= 0xFF, name
        assert isinstance(extended, bool), name


def test_letters_digits_and_function_keys_keep_their_windows_codes():
    assert key_code("KeyA") == (0x41, False)
    assert key_code("KeyZ") == (0x5A, False)
    assert key_code("Digit0") == (0x30, False)
    assert key_code("Digit9") == (0x39, False)
    assert key_code("F1") == (0x70, False)
    assert key_code("F12") == (0x7B, False)


def test_modifiers_keep_left_and_right_identity():
    assert key_code("ShiftLeft") == (0xA0, False)
    assert key_code("ShiftRight") == (0xA1, False)
    assert key_code("ControlLeft") == (0xA2, False)
    assert key_code("ControlRight") == (0xA3, True)
    assert key_code("AltLeft") == (0xA4, False)
    assert key_code("AltRight") == (0xA5, True)
    assert key_code("MetaLeft") == (0x5B, True)
    assert key_code("MetaRight") == (0x5C, True)


def test_oem_punctuation_is_accepted_so_layout_decides_the_character():
    # A physical key must reach the remote layout; the host never pre-translates
    # it into text, which is what silently dropped punctuation before.
    for key in ("Semicolon", "Equal", "Comma", "Minus", "Period", "Slash",
                "Backquote", "BracketLeft", "Backslash", "BracketRight", "Quote",
                "IntlBackslash", "IntlRo"):
        assert accepted(key)["key"] == key


def test_numpad_locks_and_input_method_keys_are_accepted():
    for key in ("Numpad0", "Numpad9", "NumpadAdd", "NumpadSubtract", "NumpadMultiply",
                "NumpadDivide", "NumpadDecimal", "NumpadEnter", "NumpadSeparator",
                "CapsLock", "NumLock", "ScrollLock",
                "Convert", "NonConvert", "KanaMode", "Lang1", "Lang5", "Process"):
        assert accepted(key)["key"] == key


def test_numpad_enter_shares_the_return_code_but_stays_extended():
    assert key_code("NumpadEnter") == (0x0D, True)
    assert key_code("Enter") == (0x0D, False)


def test_unknown_and_fabricated_keys_are_still_rejected():
    for key in ("", "runShell", "Keya", "F13", "NumpadEqual", "keyDown", "KeyAA", None, 5):
        with pytest.raises(DesktopError):
            validate_input({"seq": 1, "kind": "key_down", "key": key, **FRAME})


def test_key_up_uses_the_same_table():
    assert validate_input({"seq": 1, "kind": "key_up", "key": "Semicolon", **FRAME})["key"] == "Semicolon"


def test_key_code_reports_unsupported_names():
    with pytest.raises(ValueError):
        key_code("NotAKey")
# HASHI-Fingerprint: hfp_1618e500ae894a198487d679ebe1710d

def test_the_scan_code_is_the_physical_key_not_the_host_layout():
    """Injection sends where the key sits, so the remote layout decides."""
    from orchestrator.desktop_keys import key_scan

    assert key_scan("KeyY") == (0x15, False)          # Z row of a QWERTY, not a character
    assert key_scan("Semicolon") == (0x27, False)     # a US position the target may re-map
    assert key_scan("Numpad7") == (0x47, False)       # same position, no extended prefix
    assert key_scan("Home") == (0x47, True)           # ...and the extended neighbour
    assert key_scan("ArrowUp") == (0x48, True)
    assert key_scan("Process") == (0, False)          # abstract: virtual key only


def test_every_key_the_contract_accepts_has_a_physical_position_or_is_abstract():
    from orchestrator.desktop_keys import _ABSTRACT, _SCANS

    assert KEY_NAMES - set(_SCANS) == set(_ABSTRACT)


class _FakeWin32:
    """Records what the injector asks the operating system to press."""

    KEYEVENTF_EXTENDEDKEY = 0x0001
    KEYEVENTF_KEYUP = 0x0002
    KEYEVENTF_SCANCODE = 0x0008

    def __init__(self):
        self.sent = []

    def __getattr__(self, name):
        raise AssertionError(f"unexpected Win32 use: {name}")

    def _keyboard_input(self, vk=0, scan=0, flags=0):
        return {"vk": vk, "scan": scan, "flags": flags}

    def _send_inputs(self, items):
        self.sent.extend(items)


def _injector():
    from contextlib import nullcontext
    from tools.windows_helper import desktop_capture

    instance = desktop_capture.NativeDesktop.__new__(desktop_capture.NativeDesktop)
    instance.keys = set()
    instance.buttons = set()
    instance.win32 = _FakeWin32()
    instance.available = lambda: None
    instance.dpi = lambda: nullcontext()
    return instance


def test_an_injected_keystroke_carries_no_virtual_key():
    """A scan-code press is what a real keyboard sends; a fixed VK is not."""
    instance = _injector()
    instance.inject({"kind": "key_down", "key": "KeyY"})
    instance.inject({"kind": "key_up", "key": "KeyY"})
    assert [(item["scan"], item["vk"], item["flags"]) for item in instance.win32.sent] == [
        (0x15, 0, 0x0008),
        (0x15, 0, 0x0008 | 0x0002),
    ]


def test_an_extended_key_is_pressed_as_its_own_position():
    """Home and Numpad7 share a scan code; only the prefix tells them apart."""
    instance = _injector()
    instance.inject({"kind": "key_down", "key": "Home", **FRAME})
    instance.inject({"kind": "key_down", "key": "Numpad7", **FRAME})
    assert [(item["scan"], item["flags"]) for item in instance.win32.sent] == [
        (0x47, 0x0008 | 0x0001),
        (0x47, 0x0008),
    ]


def test_a_normal_release_and_a_reset_emit_the_same_key_identity():
    """Reset must release what key_down pressed, not a fixed virtual key."""
    via_up = _injector()
    via_up.inject({"kind": "key_down", "key": "Semicolon", **FRAME})
    via_up.inject({"kind": "key_up", "key": "Semicolon", **FRAME})

    via_reset = _injector()
    via_reset.inject({"kind": "key_down", "key": "Semicolon", **FRAME})
    via_reset.reset()

    assert via_up.win32.sent[-1] == via_reset.win32.sent[-1]
    assert via_up.win32.sent[-1]["scan"] == 0x27 and via_up.win32.sent[-1]["vk"] == 0


def test_blurring_while_a_key_is_held_releases_that_physical_key():
    """Focus loss on a held letter stays on the pressed scan code."""
    instance = _injector()
    instance.inject({"kind": "key_down", "key": "KeyY", **FRAME})
    pressed = instance.win32.sent[-1]

    instance.reset()  # blur -> the surface sends one reset

    released = instance.win32.sent[-1]
    assert (released["scan"], released["vk"]) == (0x15, 0)
    assert released["flags"] == pressed["flags"] | 0x0002
    assert instance.keys == set()


def test_reset_keeps_the_virtual_key_for_abstract_keys():
    """A key with no physical position has nothing to scan: release by VK."""
    instance = _injector()
    instance.inject({"kind": "key_down", "key": "Process", **FRAME})
    instance.reset()
    released = instance.win32.sent[-1]
    assert (released["vk"], released["scan"]) == (0xE5, 0)
    assert released["flags"] == 0x0002
