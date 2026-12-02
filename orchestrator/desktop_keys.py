"""Canonical ``KeyboardEvent.code`` to Windows virtual-key mapping.

The desktop input contract and the Windows injector must agree: every key the
contract accepts has to be a key the host can actually press, and a key the
host can press must not be rejected by the contract. Keeping the single table
here makes that agreement structural instead of a comment that drifts.

Key names follow the DOM ``KeyboardEvent.code`` values so the browser can send
``event.code`` unchanged. Only physical keys live here; text that a layout or
an input method produces is carried by ``key``/``text`` inputs instead.
"""

from __future__ import annotations

#: ``KeyboardEvent.code`` -> (virtual-key code, extended-key flag).
_KEY_CODES: dict[str, tuple[int, bool]] = {}


def _add(name: str, virtual_key: int, extended: bool = False) -> None:
    _KEY_CODES[name] = (virtual_key, extended)


for _index, _letter in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
    _add(f"Key{_letter}", 0x41 + _index)
for _digit in range(10):
    _add(f"Digit{_digit}", 0x30 + _digit)
for _number in range(1, 13):
    _add(f"F{_number}", 0x70 + _number - 1)

# Editing and navigation. Windows reports the navigation cluster and the
# numpad keys that share a virtual key through the extended-key prefix.
_add("Enter", 0x0D)
_add("Tab", 0x09)
_add("Escape", 0x1B)
_add("Backspace", 0x08)
_add("Space", 0x20)
# Modifiers keep their left/right identity so shortcuts stay balanced.
_add("ShiftLeft", 0xA0)
_add("ShiftRight", 0xA1)
_add("ControlLeft", 0xA2)
_add("ControlRight", 0xA3, True)
_add("AltLeft", 0xA4)
_add("AltRight", 0xA5, True)
_add("MetaLeft", 0x5B, True)
_add("MetaRight", 0x5C, True)
_add("Delete", 0x2E, True)
_add("Insert", 0x2D, True)
_add("Home", 0x24, True)
_add("End", 0x23, True)
_add("PageUp", 0x21, True)
_add("PageDown", 0x22, True)
_add("ArrowUp", 0x26, True)
_add("ArrowDown", 0x28, True)
_add("ArrowLeft", 0x25, True)
_add("ArrowRight", 0x27, True)

# OEM punctuation. These carry the characters a US layout prints, so a remote
# layout decides what they produce; never pre-translate them into text.
_add("Semicolon", 0xBA)
_add("Equal", 0xBB)
_add("Comma", 0xBC)
_add("Minus", 0xBD)
_add("Period", 0xBE)
_add("Slash", 0xBF)
_add("Backquote", 0xC0)
_add("BracketLeft", 0xDB)
_add("Backslash", 0xDC)
_add("BracketRight", 0xDD)
_add("Quote", 0xDE)
_add("IntlBackslash", 0xE2)
# ABNT (Brazilian) and Japanese keyboards keep a distinct key here.
_add("IntlRo", 0xC1)

# Numpad. NumLock state decides whether the key types a digit or navigates.
for _digit in range(10):
    _add(f"Numpad{_digit}", 0x60 + _digit)
_add("NumpadMultiply", 0x6A)
_add("NumpadAdd", 0x6B)
_add("NumpadSeparator", 0x6C)
_add("NumpadSubtract", 0x6D)
_add("NumpadDecimal", 0x6E)
_add("NumpadDivide", 0x6F, True)
_add("NumpadEnter", 0x0D, True)

# Lock and system keys.
_add("CapsLock", 0x14)
_add("NumLock", 0x90, True)
_add("ScrollLock", 0x91, True)
_add("PrintScreen", 0x2C, True)
_add("Pause", 0x13)
_add("ContextMenu", 0x5D, True)

# Input-method keys. The remote input method turns these into a composition
# step; the browser only forwards the physical key.
_add("Convert", 0x1C)
_add("NonConvert", 0x1D)
_add("KanaMode", 0x15)
_add("Lang1", 0x15)
_add("Lang2", 0x17)
_add("Lang3", 0x18)
_add("Lang4", 0x19)
_add("Lang5", 0x1F)
_add("HanjaMode", 0x19)
_add("HangulMode", 0x15)
_add("JunjaMode", 0x17)
_add("KanjiMode", 0x19)
_add("Process", 0xE5)

#: Every accepted key name. Validation uses this set; injection uses the table.
KEY_NAMES = frozenset(_KEY_CODES)


def key_code(name: str) -> tuple[int, bool]:
    """Return ``(virtual_key, extended)`` for a contract-accepted key name."""
    try:
        return _KEY_CODES[name]
    except KeyError:
        raise ValueError(f"unsupported desktop key: {name}") from None
# HASHI-Fingerprint: hfp_44f03a48903542ae9b3ce291ea0563aa
