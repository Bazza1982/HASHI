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
